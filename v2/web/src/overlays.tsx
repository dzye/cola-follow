import { useState, type ReactNode } from "react";
import Modal from "./sera/modal";
import Button from "./sera/button";

export function EditorDialog({
  title,
  close,
  busy = false,
  children,
  wide = false,
}: {
  title: string;
  close: () => void;
  busy?: boolean;
  children: ReactNode;
  wide?: boolean;
}) {
  return (
    <Modal
      open
      title={title}
      onClose={close}
      dismissible={!busy}
      hideClose={busy}
      size={wide ? "xl" : "lg"}
      animation="fade"
      className="edit-dialog"
      bodyClassName="edit-body maintenance"
    >
      {children}
    </Modal>
  );
}

export function Paged({ children }: { children: ReactNode[] | undefined }) {
  const [page, setPage] = useState(1);
  const total = children?.length ?? 0;
  const last = Math.max(1, Math.ceil(total / 10));
  const current = Math.min(page, last);
  if (current !== page) setPage(current);
  return (
    <>
      {children?.slice((current - 1) * 10, current * 10)}
      {last > 1 && (
        <Pager
          number={current}
          total={total}
          next={current < last ? current + 1 : null}
          go={setPage}
        />
      )}
    </>
  );
}

export function Pager({
  number,
  next,
  total,
  go,
  children,
}: {
  children?: ReactNode;
  number: number;
  next: number | null;
  total?: number;
  go: (v: number) => void;
}) {
  if (total === 0 && number === 1 && !next && !children) return null;
  return (
    <div className="line pager">
      {children}
      {total !== undefined && <small>共 {total} 条</small>}
      {next || number > 1 ? (
        <div className="line page-buttons">
          <Button
            variant="outline"
            disabled={number === 1}
            onClick={() => go(number - 1)}
          >
            上一页
          </Button>
          {number}
          <Button
            variant="outline"
            disabled={!next}
            onClick={() => next && go(next)}
          >
            下一页
          </Button>
        </div>
      ) : null}
    </div>
  );
}
