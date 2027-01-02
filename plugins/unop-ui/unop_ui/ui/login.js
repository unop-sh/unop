import { $, api, visible } from "/kit.js";

$("login").addEventListener("submit", async event => {
  event.preventDefault();
  try {
    await api("/login", { token: $("token").value });
    location.assign("/");
  } catch (error) {
    $("message").textContent = visible(`Sign-in failed: ${error.message}`);
    $("message").hidden = false;
    $("token").select();
  }
});

// A page of the operator can have no #sso.
if ($("sso")) api("/login/options").then(options => { $("sso").hidden = !options.sso; if (options.users && $("where")) $("where").textContent = "Each person has a separate token. The operator of this server gives you yours."; }, () => {});
