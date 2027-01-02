// The tab "Sessions" in a real browser, with a real server. test_sessions.py starts it.
import { check, test } from "../../../unop-ui/tests/browser.mjs";

const url = process.env.UNOP_URL;
const text = selector => `(document.querySelector(${JSON.stringify(selector)})?.innerText ?? "")`;
const list = text("#sessions-list");
const press = label => `[...document.querySelectorAll('#sessions button')].find(item => item.innerText.trim() === ${JSON.stringify(label)} || item.getAttribute("aria-label") === ${JSON.stringify(label)}).click()`;
const yes = "document.querySelector('dialog[open] button[value=yes]').click()";
const status = token => fetch(`${url}/api/runs`, { headers: { Authorization: `Bearer ${token}` } }).then(reply => reply.status);
const lease = async (user, label) => (await (await fetch(`${url}/api/sessions`, { method: "POST", headers: { Authorization: `Bearer ${process.env[user]}` }, body: JSON.stringify({ label }) })).json()).token;

await test(async page => {
  await page.size(1280, 900);
  async function enter(token, name) {
    await page.until(`location.pathname === "/login" && document.readyState === "complete"`);
    await page.type(token);
    await page.key("Enter");
    await page.until(`${text("#user")} === "Signed in as ${name}"`);
    await page.until(`document.querySelector("#tab-sessions")`);
    await page.click("#tab-sessions");
    await page.until(`${list}.includes("Chrome on")`);
  }
  /** The browser reports the 401 that a revocation causes. This test wants it. */
  const forget = () => page.problems.splice(0, page.problems.length, ...page.problems.filter(line => !/status of 401|Sign in again/.test(line)));
  const laptop = await lease("ALICE", "alice-laptop"), hostile = await lease("ALICE", "<img src=x onerror=alert(1)>"), bob = [await lease("BOB", "bob-one"), await lease("BOB", "bob-two")];

  // A user sees and ends only the own sessions.
  await page.go(`${url}/login`);
  await enter(process.env.ALICE, "alice");
  let seen = await page.run(text("#sessions"));
  check(seen.includes("alice-laptop") && seen.includes("<img src=x") && !seen.includes("bob"), seen);
  check(!/Disconnect everyone|Disconnect all of/.test(seen), "no button of an admin for alice");
  check(await page.run("!document.querySelector('#sessions img')"), "a label is only text");
  await page.shot("sessions-user");
  await page.run(press("Disconnect alice-laptop of alice"));
  await page.until("document.querySelector('#confirm-title')?.checkVisibility()");
  await page.run("document.querySelector('dialog[open] button[value=no]').click()");
  check(await status(laptop) === 200, "Cancel changes nothing");
  await page.run(press("Disconnect alice-laptop of alice"));
  await page.run(yes);
  await page.until(`!${list}.includes("alice-laptop")`);
  check(await status(laptop) === 401 && await status(hostile) === 200, "one session has ended");
  await page.run("document.querySelector('#sessions article:has(.ok) button').click()");
  await page.run(yes);
  await page.until("location.pathname === '/login'");
  forget();

  // The admin ends all sessions of a user, then all.
  await enter(process.env.ADMIN, "admin");
  seen = await page.run(text("#sessions"));
  check(["bob-one", "bob-two", "Disconnect everyone", "Disconnect all of bob"].every(words => seen.includes(words)), seen);
  await page.shot("sessions-admin");
  await page.size(375, 800);
  check(await page.run("document.documentElement.scrollWidth <= 375"), "the tab fits a phone");
  check(await page.run("[...document.querySelectorAll('#sessions button')].every(item => item.getBoundingClientRect().height < 60 && item.getBoundingClientRect().right <= 375)"), "each button is readable on a phone");
  await page.shot("sessions-phone");
  await page.size(1280, 900);
  await page.run(press("Disconnect all of bob"));
  await page.shot("sessions-question");
  await page.run(yes);
  await page.until(`!${list}.includes("bob-one") && !${list}.includes("bob-two")`);
  check(await status(bob[0]) === 401 && await status(bob[1]) === 401 && await status(hostile) === 200, "bob is out, alice is not");
  await page.run(press("Disconnect everyone"));
  await page.run(yes);
  await page.until("location.pathname === '/login'");
  check(await status(hostile) === 401 && await status(process.env.ADMIN) === 200, "only the token of the server is left");
  forget();

  // A revocation from outside: the open page goes to the sign-in.
  await enter(process.env.ADMIN, "admin");
  await fetch(`${url}/api/sessions/revoke-all`, { method: "POST", headers: { Authorization: `Bearer ${process.env.ADMIN}` }, body: "{}" });
  await page.until("location.pathname === '/login'");
  forget();
});
