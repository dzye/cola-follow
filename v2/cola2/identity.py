from secrets import compare_digest
from sqlite3 import IntegrityError
from threading import BoundedSemaphore
from typing import Annotated, Literal

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Query, Request, Response
from pydantic import Field, StringConstraints

from .common import Body, Store, digest, fail, now, page, token

router = APIRouter()
hasher = PasswordHasher()
pool = BoundedSemaphore(2)
dummy = hasher.hash(token())
COOKIE = "cola2_sid"
FIELDS = "id,username,display,role,status,revision,created,last_login"
Role = Literal["member", "admin"]
Username = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=r"^[a-zA-Z0-9_.-]{3,32}$")
]
Password = Annotated[str, Field(min_length=15, max_length=128)]
Display = Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)]


class Credentials(Body):
    username: str = Field(max_length=128)
    password: str = Field(max_length=128)
    remember: bool = False


class Setup(Body):
    code: str = Field(min_length=24, max_length=128)
    username: Username
    password: Password


class UserForm(Body):
    username: Username
    display: Display = ""
    role: Role = "member"


class Redeem(Body):
    code: str = Field(min_length=24, max_length=128)
    password: Password


class Confirm(Body):
    username: Username
    password: str = Field(max_length=128)


class Personal(Body):
    display: Display


class Change(Body):
    current: str = Field(max_length=128)
    password: Password


def audit(db, req, actor, target, action):
    db.execute(
        "INSERT INTO audit(actor,target,action,at,request_id) VALUES (?,?,?,?,?)",
        (actor, target, action, now(), req.state.trace),
    )


def public(row):
    return {k: row[k] for k in FIELDS.split(",")}


def actor(db, req, admin=False):
    row = db.execute(
        """SELECT u.* FROM sessions s JOIN users u ON s.owner=u.id AND s.epoch=u.epoch
    WHERE digest=? AND status='active' AND expires>? AND seen+idle>?""",
        (digest(req.cookies.get(COOKIE, "")), now(), now()),
    ).fetchone()
    if not row:
        fail(401, "UNAUTHENTICATED", "请重新登录")
    if req.headers.get("x-cola-actor", row["id"]) != row["id"]:
        fail(401, "SWITCHED", "登录账号已变化")
    if admin and row["role"] != "admin":
        fail(403, "FORBIDDEN", "需要管理员权限")
    return row


def matches(encoded, secret):
    with pool:
        try:
            return hasher.verify(encoded or dummy, secret)
        except VerifyMismatchError:
            return False


def make_hash(password):
    with pool:
        return hasher.hash(password)


def issue(db, req, res, user, remember=False):
    sid = token()
    ttl = 604800 if remember else 86400
    db.execute(
        "DELETE FROM sessions WHERE expires<=? OR seen+idle<=? OR digest=?",
        (now(), now(), digest(req.cookies.get(COOKIE, ""))),
    )
    db.execute(
        "INSERT INTO sessions VALUES(?,?,?,?,?,?)",
        (
            digest(sid),
            user["id"],
            user["epoch"],
            now() + ttl,
            now(),
            ttl if remember else 43200,
        ),
    )
    res.set_cookie(
        COOKIE,
        sid,
        httponly=True,
        samesite="strict",
        secure=req.url.scheme == "https",
        path="/api/v2",
        max_age=ttl if remember else None,
    )


def throttle(store, req, scope):
    # Reserve a slot before any password work, including concurrent requests.
    keys = (digest("ip:" + req.client.host), digest("subject:" + scope))
    with store.transaction(True) as db:
        db.execute("DELETE FROM throttles WHERE until<=?", (now(),))
        for k, limit in zip(keys, (40, 8)):
            n = db.execute(
                """INSERT INTO throttles VALUES(?,1,?) ON CONFLICT(scope)
             DO UPDATE SET attempts=attempts+1 RETURNING attempts""",
                (k, now() + 300),
            ).fetchone()[0]
            if n > limit:
                fail(429, "LIMIT", "尝试次数过多，请稍后再试")
    return keys


def release(db, keys):
    db.executemany(
        "UPDATE throttles SET attempts=max(0,attempts-1) WHERE scope=?",
        [(k,) for k in keys],
    )


def revision(req, user):
    if req.headers.get("if-match", "") != str(user["revision"]):
        fail(412, "VERSION_CONFLICT", "数据已变化，请刷新后重试")


def target(db, uid):
    u = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not u:
        fail(404, "NOT_FOUND", "用户不存在")
    return u


def suspend_rules(db, uid):
    db.execute("DELETE FROM external_videos WHERE owner=?", (uid,))
    db.execute(
        "UPDATE media_plans SET enabled=0,due=NULL,revision=revision+1 WHERE scope=?",
        (uid,),
    )
    db.execute("DELETE FROM media_queue WHERE scope=? AND started IS NULL", (uid,))
    db.execute("DELETE FROM subtitle_choices WHERE owner=?", (uid,))
    db.execute(
        "UPDATE watches SET enabled=0,due=NULL,queued=NULL,revision=revision+1 WHERE owner=?",
        (uid,),
    )
    db.execute(
        "UPDATE cleanup_rules SET days=0,due=NULL,revision=revision+1 WHERE sub IN (SELECT id FROM subscriptions WHERE owner=?)",
        (uid,),
    )
    db.execute(
        "UPDATE subscriptions SET status='paused',due=NULL,revision=revision+1 WHERE owner=? AND status='active'",
        (uid,),
    )


def revoke(db, uid):
    db.execute("DELETE FROM sessions WHERE owner=?", (uid,))
    db.execute("DELETE FROM previews WHERE owner=?", (uid,))
    db.execute("UPDATE users SET epoch=epoch+1 WHERE id=?", (uid,))


def guard(db, user, other):
    if user["id"] == other["id"]:
        fail(409, "SELF", "不能对本人执行此操作")
    if (
        other["status"] == "active"
        and other["role"] == "admin"
        and db.execute(
            "SELECT count(*) FROM users WHERE role='admin' AND status='active'"
        ).fetchone()[0]
        <= 1
    ):
        fail(409, "LAST_ADMIN", "至少保留一位可用管理员")


def grant(db, uid, purpose):
    secret = token()
    db.execute(
        "INSERT OR REPLACE INTO grants VALUES(?,?,?,?)",
        (digest(secret), uid, purpose, now() + 1800),
    )
    return {"code": secret, "expiresIn": 1800}


def invalid():
    fail(409, "INVALID_STATE", "当前状态不允许此操作，请刷新后重试")


@router.get("/bootstrap/status")
def status(store: Store):
    with store.transaction() as db:
        return {
            "needsSetup": not bool(db.execute("SELECT 1 FROM users LIMIT 1").fetchone())
        }


@router.post("/bootstrap/claim", status_code=201)
def claim(body: Setup, store: Store, req: Request):
    if not status(store)["needsSetup"]:
        invalid()
    keys = throttle(store, req, "setup")
    try:
        code = store.setup.read_text().strip()
    except FileNotFoundError:
        invalid()
    if not compare_digest(code.encode(), body.code.encode()):
        fail(403, "BAD_CODE", "初始化凭据无效")
    password = make_hash(body.password)
    with store.transaction(True) as db:
        if db.execute("SELECT 1 FROM users").fetchone():
            invalid()
        uid = token()
        db.execute(
            "INSERT INTO users(id,username,display,role,status,password,created) VALUES(?,?,'','admin','active',?,?)",
            (uid, body.username, password, now()),
        )
        audit(db, req, uid, uid, "claim")
        release(db, keys)
    store.setup.unlink(missing_ok=True)
    return {"ok": True}


@router.post("/sessions")
def login(body: Credentials, store: Store, req: Request, res: Response):
    name = body.username.strip()
    keys = throttle(store, req, "login:" + name.lower())
    with store.transaction() as db:
        u = db.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()
    if (
        not matches(u and u["password"], body.password)
        or not u
        or u["status"] != "active"
    ):
        fail(401, "LOGIN_FAILED", "用户名或密码不正确，或账号不可用")
    with store.transaction(True) as db:
        fresh = target(db, u["id"])
        if fresh["epoch"] != u["epoch"] or fresh["username"].lower() != name.lower():
            invalid()
        release(db, keys)
        db.execute("UPDATE users SET last_login=? WHERE id=?", (now(), u["id"]))
        issue(db, req, res, fresh, body.remember)
        return public(target(db, u["id"]))


@router.delete("/sessions/current")
def logout(store: Store, req: Request, res: Response):
    with store.transaction(True) as db:
        db.execute(
            "DELETE FROM sessions WHERE digest=?",
            (digest(req.cookies.get(COOKIE, "")),),
        )
    res.delete_cookie(COOKIE, path="/api/v2")
    return {"ok": True}


@router.get("/me")
def me(store: Store, req: Request):
    with store.transaction() as db:
        result = public(actor(db, req))
        if req.app.state.rehearsal:
            result["rehearsal"] = True
        return result


@router.patch("/me")
def profile(body: Personal, store: Store, req: Request):
    with store.transaction(True) as db:
        u = actor(db, req)
        revision(req, u)
        db.execute(
            "UPDATE users SET display=?,revision=revision+1 WHERE id=?",
            (body.display, u["id"]),
        )
        audit(db, req, u["id"], u["id"], "profile")
        return public(target(db, u["id"]))


def verify_current(store, req, password, admin=False):
    with store.transaction() as db:
        u = actor(db, req, admin)
    keys = throttle(store, req, "verify:" + u["id"])
    if not matches(u["password"], password):
        fail(403, "VERIFY_FAILED", "当前密码不正确")
    with store.transaction(True) as db:
        release(db, keys)


@router.patch("/me/password")
def change(body: Change, store: Store, req: Request, res: Response):
    verify_current(store, req, body.current)
    password = make_hash(body.password)
    with store.transaction(True) as db:
        uid = actor(db, req)["id"]
        revoke(db, uid)
        db.execute(
            "UPDATE users SET password=?,revision=revision+1 WHERE id=?",
            (password, uid),
        )
        audit(db, req, uid, uid, "password")
        fresh = target(db, uid)
        issue(db, req, res, fresh)
        return public(fresh)


@router.post("/activations/redeem")
def redeem(body: Redeem, store: Store, req: Request):
    keys = throttle(store, req, "redeem:" + body.code)
    password = make_hash(body.password)
    with store.transaction(True) as db:
        row = db.execute(
            "DELETE FROM grants WHERE digest=? AND expires>? RETURNING owner,purpose",
            (digest(body.code), now()),
        ).fetchone()
        if not row:
            fail(410, "EXPIRED", "凭据已过期或已使用")
        uid = row["owner"]
        if target(db, uid)["status"] != "pending":
            invalid()
        revoke(db, uid)
        db.execute(
            "UPDATE users SET password=?,status='active',revision=revision+1 WHERE id=?",
            (password, uid),
        )
        audit(db, req, uid, uid, row["purpose"])
        release(db, keys)
        return {"ok": True}


@router.get("/admin/users")
def users(
    store: Store,
    req: Request,
    q: str = "",
    role: str = "",
    status: str = "",
    pageSize: int = Query(10, ge=1, le=50),
    pageNumber: int = Query(1, alias="page", ge=1, le=1000000),
):
    with store.transaction() as db:
        actor(db, req, True)
        return page(
            db,
            """SELECT id,username,display,role,status,revision,last_login FROM users WHERE (instr(lower(username),lower(?)) OR instr(lower(display),lower(?)))
        AND (?='' OR role=?) AND CASE WHEN ?='' THEN status<>'deleted' ELSE status=? END""",
            (q, q, role, role, status, status),
            "created DESC,rowid DESC",
            pageNumber,
            pageSize,
        )


@router.get("/admin/users/{uid}")
def detail(uid: str, store: Store, req: Request):
    with store.transaction() as db:
        actor(db, req, True)
        return public(target(db, uid))


@router.get("/admin/audit")
def events(
    store: Store,
    req: Request,
    uid: str = "",
    pageNumber: int = Query(1, alias="page", ge=1, le=1000000),
):
    with store.transaction() as db:
        actor(db, req, True)
        return page(
            db,
            "SELECT id,actor,action,at FROM audit WHERE ?='' OR target=?",
            (uid, uid),
            "id DESC",
            pageNumber,
            20,
        )


@router.post("/admin/users", status_code=201)
def create(body: UserForm, store: Store, req: Request):
    with store.transaction(True) as db:
        a = actor(db, req, True)
        uid = token()
        try:
            db.execute(
                "INSERT INTO users(id,username,display,role,status,created) VALUES(?,?,?,?,'pending',?)",
                (uid, body.username, body.display, body.role, now()),
            )
        except IntegrityError:
            fail(409, "NAME_EXISTS", "该用户名已被占用")
        audit(db, req, a["id"], uid, "create")
        return {"user": public(target(db, uid)), **grant(db, uid, "activate")}


@router.patch("/admin/users/{uid}")
def edit(uid: str, body: UserForm, store: Store, req: Request):
    with store.transaction(True) as db:
        a = actor(db, req, True)
        u = target(db, uid)
        revision(req, u)
        if u["status"] == "deleted":
            invalid()
        if u["role"] != body.role:
            guard(db, a, u)
            suspend_rules(db, uid)
            revoke(db, uid)
            db.execute("DELETE FROM grants WHERE owner=?", (uid,))
        try:
            db.execute(
                "UPDATE users SET username=?,role=?,display=?,revision=revision+1 WHERE id=?",
                (body.username, body.role, body.display, uid),
            )
        except IntegrityError:
            fail(409, "NAME_EXISTS", "该用户名已被占用")
        audit(db, req, a["id"], uid, "edit")
        return public(target(db, uid))


@router.post("/admin/users/{uid}/reset-grant")
def reset(uid: str, body: Confirm, store: Store, req: Request):
    verify_current(store, req, body.password, True)
    with store.transaction(True) as db:
        a = actor(db, req, True)
        u = target(db, uid)
        revision(req, u)
        guard(db, a, u)
        if body.username != u["username"] or u["status"] not in ("active", "pending"):
            invalid()
        suspend_rules(db, uid)
        revoke(db, uid)
        db.execute(
            "UPDATE users SET status='pending',password=NULL,revision=revision+1 WHERE id=?",
            (uid,),
        )
        audit(db, req, a["id"], uid, "reset-grant")
        return grant(db, uid, "reset")


@router.post("/admin/users/{uid}/{action}")
def manage(
    uid: str,
    action: Literal["disable", "enable", "restore", "revoke-sessions"],
    store: Store,
    req: Request,
):
    with store.transaction(True) as db:
        a = actor(db, req, True)
        u = target(db, uid)
        revision(req, u)
        guard(db, a, u)
        if action == "revoke-sessions":
            db.execute("DELETE FROM sessions WHERE owner=?", (uid,))
        else:
            before, after = {
                "disable": (("active", "pending"), "disabled"),
                "enable": (("disabled",), "active" if u["password"] else "pending"),
                "restore": (("deleted",), "disabled"),
            }[action]
            if u["status"] not in before:
                invalid()
            suspend_rules(db, uid)
            revoke(db, uid)
            db.execute("DELETE FROM grants WHERE owner=?", (uid,))
            db.execute(
                "UPDATE users SET status=?,revision=revision+1 WHERE id=?", (after, uid)
            )
        audit(db, req, a["id"], uid, action)
        return public(target(db, uid))


@router.delete("/admin/users/{uid}")
def remove(uid: str, body: Confirm, store: Store, req: Request):
    verify_current(store, req, body.password, True)
    with store.transaction(True) as db:
        a = actor(db, req, True)
        u = target(db, uid)
        revision(req, u)
        guard(db, a, u)
        if body.username != u["username"] or u["status"] != "disabled":
            invalid()
        db.execute(
            "UPDATE users SET status='deleted',revision=revision+1 WHERE id=?", (uid,)
        )
        audit(db, req, a["id"], uid, "delete")
        return {"ok": True}
