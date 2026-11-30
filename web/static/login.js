"use strict";
const byId = (id) => document.getElementById(id);

fetch("/api/strings").then((r) => r.json()).then(({ language, strings }) => {
  document.documentElement.lang = language;
  byId("label").textContent = strings["web.password"];
  byId("submit").textContent = strings["web.login"];
}).catch(() => {});

byId("login").addEventListener("submit", async (event) => {
  event.preventDefault();
  byId("submit").disabled = true;
  byId("error").textContent = "";
  try {
    const response = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: byId("password").value }),
    });
    if (response.ok) {
      location.replace("/");
      return;
    }
    byId("error").textContent = (await response.json()).error;
  } catch (error) {
    byId("error").textContent = String(error.message || error);
  }
  byId("submit").disabled = false;
  byId("password").select();
});
