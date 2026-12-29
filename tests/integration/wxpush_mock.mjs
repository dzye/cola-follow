// Preload only in the networkless test container. Keep WXPush's real HTTP
// listener, authorization, request parsing and response handling intact.
import assert from 'node:assert/strict';

globalThis.fetch = async (url, options) => {
  assert.equal(options.method, 'POST');
  const body = JSON.parse(options.body);
  if (url === 'https://api.weixin.qq.com/cgi-bin/stable_token') {
    assert.deepEqual(body, {
      appid: 'fake-app', secret: 'fake-secret', grant_type: 'client_credential', force_refresh: false
    });
    console.log('token');
    return Response.json({access_token: 'fake-access'});
  }
  assert.equal(url, 'https://api.weixin.qq.com/cgi-bin/message/template/send?access_token=fake-access');
  assert.equal(body.touser, 'fake-user');
  assert.equal(body.template_id, 'fake-template');
  if (body.data.title.value.includes('自动换源已达上限')) {
    assert.equal(body.data.title.value, '订阅剧集 第1季 第4–5集 · 自动换源已达上限');
    assert.match(body.data.content.value, /已跨站换源 2 次，上限 2 次/);
    console.log('limit');
    return Response.json({errcode: 0, errmsg: 'ok', msgid: 1235});
  }
  assert.equal(body.data.title.value, '可乐追剧 · 测试');
  if (body.data.content.value === '拒收') {
    console.log('rejected');
    return Response.json({errcode: 40037, errmsg: 'invalid template_id: fake-private-detail'});
  }
  assert.equal(body.data.content.value, '《测试 & 演示》S01E03\n下载完成 100%');
  console.log('template');
  return Response.json({errcode: 0, errmsg: 'ok', msgid: 1234});
};
