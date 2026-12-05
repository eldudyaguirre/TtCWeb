# Extensión Chrome: TotalCounts - Ingreso SRI e IESS

La extensión abre el portal SRI o IESS desde TotalCounts, rellena las credenciales del cliente seleccionado y envía el formulario de acceso. En el portal del IESS, después del inicio de sesión, también selecciona automáticamente la primera sucursal disponible y pulsa **Continuar** para llegar al panel principal.

## Instalar en Chrome (una sola vez)

1. Descarga la carpeta `chrome-extension-sri` desde el repositorio de TtCWeb o copia sus archivos a una carpeta local.
2. Abre `chrome://extensions` en Google Chrome.
3. Activa **Modo de desarrollador**.
4. Pulsa **Cargar descomprimida** y selecciona la carpeta `chrome-extension-sri`.
5. Deja la extensión habilitada y abre/recarga TtCWeb.

## Actualizar la extensión

Cuando se publiquen cambios en GitHub, copia los archivos nuevos de `chrome-extension-sri` a la carpeta local que Chrome tiene cargada. Después abre `chrome://extensions` y pulsa **Recargar** en la tarjeta de TotalCounts - Ingreso SRI e IESS. La extensión cargada como «descomprimida» no se actualiza sola.

## Automatización IESS

- La extensión espera a que el portal muestre el formulario `frmSucursalIni`.
- Detecta la primera fila de sucursal (`frmSucursalIni:sucursalList:n:0`).
- Si no está seleccionada, hace clic en esa fila y comprueba que RichFaces la marque como seleccionada.
- Pulsa el botón real `frmSucursalIni:j_id47` (Continuar), conservando el formulario y el estado de sesión JSF del IESS.
- No envía una petición HTTP fabricada ni modifica el `ViewState`.
- Si el portal cambia sus identificadores o estructura, la extensión no fuerza el envío y habrá que actualizar los selectores.

## Privacidad

- La extensión se ejecuta en las páginas de TotalCounts, SRI e IESS declaradas en `manifest.json`.
- No guarda las claves en almacenamiento persistente ni las envía a un servicio externo.
- La clave se transmite desde la página autenticada de TotalCounts a la extensión y al formulario del portal correspondiente para rellenarlo.
- El inicio automático se limita al formulario de acceso y a una única acción de continuación por documento IESS.
- Si el portal rechaza las credenciales o solicita una verificación adicional, el usuario debe completar esa validación.

## Nota

Esta es una extensión para cargar localmente en Chrome, no publicada en Chrome Web Store. Los selectores de los portales pueden requerir ajustes si cambian sus formularios.
