(() => {
  if (window.__ttcIESSListenerReady) return;
  window.__ttcIESSListenerReady = true;

  const visible = el => el instanceof HTMLInputElement &&
    el.getClientRects().length > 0 && !el.disabled && el.type !== "hidden";

  function setValue(el, value) {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
    if (setter) setter.call(el, value); else el.value = value;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function fill(credentials) {
    const inputs = Array.from(document.querySelectorAll("input")).filter(visible);
    const password = inputs.find(el => el.type === "password");
    if (!password) return false;
    const user = inputs.find(el => el !== password &&
      /cedula|c[eé]dula|usuario|identificaci/i.test(
        [el.name, el.id, el.placeholder, el.getAttribute("aria-label"), el.parentElement?.innerText]
          .filter(Boolean).join(" ")
      )) || inputs.find(el => el !== password &&
        ["text", "tel", "number"].includes((el.type || "").toLowerCase()));
    if (!user) return false;

    setValue(user, credentials.usuario);
    setValue(password, credentials.clave);
    if (user.value !== credentials.usuario || password.value !== credentials.clave) return false;

    document.documentElement.dataset.ttcIessFillStatus = "filled";
    setTimeout(() => {
      if (!visible(user) || !visible(password) ||
          user.value !== credentials.usuario || password.value !== credentials.clave) {
        document.documentElement.dataset.ttcIessFillStatus = "verification-failed";
        return;
      }
      const submit = Array.from(document.querySelectorAll("button,input[type='submit'],input[type='button']"))
        .filter(el => el.getClientRects().length && !el.disabled)
        .find(el => /ingresar|aceptar|entrar/i.test(
          (el.innerText || el.value || el.getAttribute("aria-label") || "").trim()
        ));
      if (submit) {
        document.documentElement.dataset.ttcIessFillStatus = "submitting";
        submit.click();
      } else if (user.form || password.form) {
        document.documentElement.dataset.ttcIessFillStatus = "submitting";
        (user.form || password.form).requestSubmit();
      } else {
        document.documentElement.dataset.ttcIessFillStatus = "submit-not-found";
      }
    }, 400);
    return true;
  }

  // Después del login, el IESS puede mostrar "Escoja una Sucursal".
  // La primera fila se identifica por el ID estable generado por RichFaces.
  // Se conserva la sesión JSF y se pulsa el submit real del formulario.
  function continueFromBranchSelection() {
    if (document.documentElement.dataset.ttcIessBranchStatus) return;

    let attempts = 0;
    const timer = setInterval(() => {
      attempts += 1;

      const form = document.getElementById("frmSucursalIni");
      const firstRow = document.querySelector(
        '[id="frmSucursalIni:sucursalList:n:0"]'
      );

      if (!form || !firstRow) {
        if (attempts >= 60) {
          clearInterval(timer);
          document.documentElement.dataset.ttcIessBranchStatus = "branch-screen-not-found";
        }
        return;
      }

      const selected = firstRow.classList.contains("rich-sdt-row-selected");
      if (!selected) {
        if (!firstRow.dataset.ttcSelectionRequested) {
          firstRow.dataset.ttcSelectionRequested = "1";
          firstRow.click();
        }
        return;
      }

      const continuar = form.querySelector(
        'input[type="submit"][name="frmSucursalIni:j_id47"]'
      );
      if (!continuar || continuar.disabled) {
        if (attempts >= 60) {
          clearInterval(timer);
          document.documentElement.dataset.ttcIessBranchStatus = "continue-button-not-found";
        }
        return;
      }

      clearInterval(timer);
      document.documentElement.dataset.ttcIessBranchStatus = "submitting";
      continuar.click();
    }, 500);
  }

  // En la pantalla de login no existe el formulario de sucursal.
  // Tras autenticarse, el nuevo documento vuelve a ejecutar este script.
  continueFromBranchSelection();

  chrome.runtime.onMessage.addListener(message => {
    if (message?.type !== "TTCWEB_FILL_IESS_CREDENTIALS") return;
    const credentials = { usuario: String(message.usuario || ""), clave: String(message.clave || "") };
    document.documentElement.dataset.ttcIessFillStatus = "credentials-received";
    let attempts = 0;
    const timer = setInterval(() => {
      if (fill(credentials)) clearInterval(timer);
      else if (++attempts >= 45) {
        clearInterval(timer);
        document.documentElement.dataset.ttcIessFillStatus = "fields-not-found";
      }
    }, 500);
  });
})();
