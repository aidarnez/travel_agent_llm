const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(require.resolve('../web/index.html'), 'utf8');

function form(api) {
  const ctx = vm.createContext({
    api, esc: s => s, loginRefresh() {}, render() {},
    setTimeout() {}, setInterval() {}, clearInterval() {}
  });
  vm.runInContext(html.slice(html.indexOf('const MAIL_ERR='), html.indexOf('async function mailVerify(')), ctx);
  return ctx;
}

test('Login keeps the email on failure and distinguishes a duplicate request', async () => {
  let count = 0;
  const ctx = form(async path => {
    assert.equal(path, '/auth/email/start');
    if (++count === 1) throw new Error('Could not send email');
    return {sent: false, resend_in: 40};
  });
  const email = 'test@example.invalid';
  await ctx.mailSend('lg', email);
  const failed = ctx.mailForm('lg');
  assert.match(failed, /Не получилось отправить письмо/);
  assert.match(failed, /data-step="email"/);
  assert.ok(failed.includes(email));
  await ctx.mailSend('lg', email);
  const previous = ctx.mailForm('lg');
  assert.match(previous, /Новый код не отправляли/);
  assert.match(previous, /data-mailresend="lg" disabled/);
  assert.match(previous, /data-step="code"/);
});

test('A double click submits only one link request', async () => {
  const calls = [];
  const ctx = form(async path => {
    calls.push(path);
    return {sent: true, resend_in: 60};
  });
  await Promise.all([1, 2].map(() => ctx.mailSend('ac', 'test@example.invalid')));
  assert.deepEqual(calls, ['/auth/link-email/start']);
  assert.match(ctx.mailForm('ac'), /data-step="code"/);
  assert.doesNotMatch(ctx.mailForm('ac'), /Новый код не отправляли/);
});
