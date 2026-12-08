# FoxProfile Hub: servidor central + navegadores en cada PC

El **hub** es un servidor FoxProfile en Docker para una red local. Guarda los perfiles (configuración, cookies, fingerprint) y los usuarios, y sirve el panel web. **No abre navegadores.** Cada operador instala el **agente** en su PC (Windows o macOS); cuando pulsa *Launch* en el panel, el navegador se abre en su propia computadora.

```
PC de ana ── navegador ──> http://hub:8000  (panel)
PC de ana ── agente ─────> hub  (recibe "abrir perfil", descarga/sube datos)
                            │
                            └── ./data  (profiles.json, camoufox_data/, hub.json)
```

## Cómo funciona

1. El operador inicia sesión en el panel con su usuario y ve **solo sus perfiles** (el admin ve todos).
2. *Launch* reserva el perfil para ese operador y envía la orden a **su** agente. Si el agente no está conectado, el panel lo dice ("Your PC: agent not running").
3. El agente descarga el perfil, lo abre con Camoufox en la PC y avisa al hub.
4. Al cerrar el navegador (o pulsar *Stop* en el panel), el agente sube los datos al hub y borra su copia local. Mientras tanto nadie más puede abrir ese perfil.

El agente se conecta hacia el hub: las PCs no necesitan abrir puertos.

**Builds de Chrome.** Cada perfil con el motor Chrome usa un build de fingerprint-chromium (hasta 20 versiones fijadas). El agente informa en cada consulta al hub del sistema de su PC y de los builds que tiene instalados (`chrome_os`, `chrome_builds` en `GET /hub/poll`). El panel solo ofrece los builds que existen para ese sistema y deshabilita *Launch* mientras falte el build del perfil o el agente no esté conectado; el botón **Instalar** al lado manda la orden `{"op": "chrome_install", "version": …}` al agente, que lo descarga y muestra el progreso en el estado de la PC. Un perfil puede pasar a un build más nuevo o volver a uno anterior (`POST /profiles/{name}/chrome-downgrade`): como Chromium no lee datos de una versión más nueva, volver borra los datos del navegador en el hub y conserva el fingerprint, las pestañas y las cookies que el agente empaquetó al cerrarlo por última vez; el agente las carga en el build anterior la próxima vez que lo abre. Si el perfil tiene datos pero aún no tiene cookies empaquetadas, el hub lo rechaza hasta que se abra y cierre una vez. Los instaladores traen el build por defecto. En *Settings › Navegadores* está la lista de builds para el sistema de esa PC, nombrados como "Chrome 150 (20261002)" (fecha de publicación de fingerprint-chromium), con **Descargar** para instalarlos antes de crear los perfiles que los usan.

## 1. Instalar el hub (servidor)

Requisitos: Docker con Compose.

```bash
git clone https://github.com/z0m0dan/foxprofile.git
cd foxprofile
cp .env.hub.example .env
# Editar .env:
#   FOXPROFILE_API_TOKEN=   (24+ caracteres aleatorios; firma las sesiones)
#   FOXPROFILE_AUTH_URL=      (API de la plataforma de identidad, p. ej. https://api.example.com)
#   FOXPROFILE_AUTH_ORIGIN=   (origen registrado para FoxProfile en esa plataforma)
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # genera un token
docker compose up -d --build
```

El panel queda en `http://<ip-del-servidor>:8000/`. Los datos viven en `./data` (respáldelo con el contenedor detenido o sin perfiles abiertos).

Actualizar: `git pull && docker compose up -d --build`.

### Dokploy

**Hub dev.** Un segundo servicio igual al de producción, pero con la rama `dev` y otro dominio, es el hub contra el que prueban los agentes dev: cada despliegue de `dev` actualiza a los agentes dev conectados a él, sin tocar a los de producción. Los cambios entran en `dev` por PR; el workflow *Sync dev with main* (`.github/workflows/sync-dev.yml`) fusiona `main` en `dev` en cada push a `main`. Conviene que el hub dev use sus propios datos y, con S3, `FOXPROFILE_S3_ENV=dev`.

1. **Create Service → Compose**, tipo *Docker Compose*, con el repositorio y la rama (`main` para producción, `dev` para el hub dev). En *Compose Path* poner `./compose.dokploy.yaml`.
2. **Environment** (Dokploy lo escribe en el `.env` que lee el contenedor):

   ```env
   FOXPROFILE_API_TOKEN=<24+ caracteres aleatorios>
   FOXPROFILE_AUTH_URL=https://api.example.com
   FOXPROFILE_AUTH_ORIGIN=https://foxprofile.example.com
   FOXPROFILE_LANG=es
   # Puerto publicado en el servidor (8000 si no se indica); dentro del contenedor es siempre 8000
   FOXPROFILE_HUB_PORT=4242
   ```

   `FOXPROFILE_AUTH_ORIGIN` tiene que ser un origen registrado para la app `foxprofile` en la plataforma de identidad (lo normal es el dominio del hub). Las variables `FOXPROFILE_S3_*` son opcionales, igual que en `.env.hub.example`.
3. **Domains → Add Domain**: el dominio del hub, servicio `hub`, puerto `8000` (el del contenedor, no `FOXPROFILE_HUB_PORT`), HTTPS con Let's Encrypt. Traefik entra por la red de Dokploy; el puerto publicado solo sirve para entrar directo por `http://<ip>:<FOXPROFILE_HUB_PORT>`.
4. **Deploy.** Comprobar `https://<dominio>/api/v1/info` (debe decir `"mode": "hub"`) y entrar al panel.
5. **Volume Backups** (opcional, recomendado): respaldar el volumen `foxprofile-data` a S3. Contiene `hub.json`, `profiles.json`, las sesiones de cada perfil (cookies) y los logs; trátelo como credenciales.

Notas:

- **Una sola réplica.** Los datos son archivos JSON escritos por un solo proceso; dos contenedores sobre el mismo volumen se pisarían.
- **No use `./data` en Dokploy.** Cada despliegue vuelve a clonar el repositorio y deja vacía esa carpeta; por eso este compose usa un volumen con nombre. Para pasar datos de un hub anterior, copie su `./data` dentro del volumen con el contenedor detenido.
- **Plataforma en el mismo servidor.** Si la API de la plataforma también corre en Dokploy, `FOXPROFILE_AUTH_URL` puede apuntar a su servicio en la red interna (`http://<servicio>:<puerto>`) en vez del dominio público: no pasa por Cloudflare ni por su protección contra bots. El `Origin` se sigue mandando igual.
- **Cloudflare delante del hub.** Con el proxy naranja, Cloudflare corta las peticiones de más de 100 MB o 100 s (planes Free y Pro). Por eso el agente sube el perfil al cerrarlo en partes de 8 MB (`PUT /hub/bundle/{name}/part`) y luego lo confirma con su SHA-256 (`?chunked=1`); una parte que falla se reintenta y una subida incompleta empieza de nuevo. La descarga al abrir también va por partes: el hub arma el ZIP en segundo plano (`POST /hub/bundle/{name}/download`) mientras el agente consulta si está listo, lo baja en partes de 8 MB, comprueba su SHA-256 y le pide al hub que lo borre.
- **Subidas lentas.** Traefik v3 corta en 60 s la lectura de una petición (`respondingTimeouts.readTimeout`). Si un perfil grande tarda más en subir desde una conexión lenta, suba ese límite en la configuración de Traefik de Dokploy (*Settings → Traefik*).
- Los agentes usan `https://<dominio>` como dirección del hub.

## 2. Usuarios y perfiles

### Inicio de sesión con la plataforma de identidad

El hub no guarda contraseñas. Cada operador entra con el correo y la contraseña de la plataforma de identidad interna: el hub los manda a `POST {FOXPROFILE_AUTH_URL}/auth/login` con la cabecera `Origin: {FOXPROFILE_AUTH_ORIGIN}`, y si la plataforma acepta, abre su propia sesión (12 h). El token de la plataforma no se guarda.

- La cuenta local se crea sola en el primer inicio de sesión, con el correo como nombre. Guarda solo lo de FoxProfile: rol, perfiles asignados, grupos y claves.
- El hub comprueba él mismo el permiso de acceso `FOXPROFILE_AUTH_ACCESS_PERMISSION` (por defecto `foxprofile:access`), aunque la plataforma ya lo haga: si la plataforma queda mal configurada, sus demás usuarios siguen sin entrar. Los admins entran siempre.
- El rol se toma de la plataforma en cada inicio de sesión: quien tenga el permiso `FOXPROFILE_AUTH_ADMIN_PERMISSION` (por defecto `foxprofile:admin`; `*:*` también vale) es *Admin*, los demás *Operator*.
- Los mensajes de la plataforma llegan traducidos: credenciales incorrectas, sin acceso (403), espera por intentos fallidos o plataforma caída (502).

Alta de FoxProfile en la plataforma (una vez):

1. Registrar la app `foxprofile` con un origen igual a `FOXPROFILE_AUTH_ORIGIN` y permiso requerido `foxprofile:access`. El hub llama desde el servidor, así que no hace falta agregar ese origen al CORS de la plataforma.
2. Crear los permisos `foxprofile:access` y `foxprofile:admin` y asignarlos a los roles que correspondan.
3. Todos los inicios de sesión llegan a la plataforma desde la IP del hub: si limita intentos fallidos por IP, una racha de errores bloquea un rato el acceso a FoxProfile para todos.

Quitar el acceso a alguien: desactivarlo en la plataforma **y** borrarlo en **Users**. Las claves del agente y de MCP no caducan y no pasan por la plataforma; borrar el usuario las invalida.

### Asignar perfiles

1. Entrar al panel con una cuenta que tenga `foxprofile:admin`.
2. **Users** (barra lateral): lista de quienes ya entraron alguna vez, con su rol. Un operador aparece después de su primer inicio de sesión.
3. Cada perfil tiene un **Operator** (en el diálogo *Edit*). Los perfiles que crea un operador quedan asignados a él. Un perfil sin asignar solo lo ven los admins.

### Grupos

Los grupos sirven para que varios operadores, cada uno en su PC, compartan un conjunto de perfiles sin reasignarlos uno por uno.

- Un perfil está en **un grupo como máximo** (campo *Group* del diálogo *Edit*). Lo ven y lo abren su operador, los admins y **todos los miembros del grupo**.
- Mientras un miembro tiene el perfil abierto, nadie más puede abrirlo; el panel muestra quién lo tiene.
- **Groups** (barra lateral): el admin crea y borra grupos y decide quién es *Lead* (líder) o *Member*.
- Un **líder** puede sumar o quitar miembros de su grupo y mover a él los perfiles que ve (o sacarlos). No crea grupos ni usuarios, y no puede nombrar ni quitar a otros líderes.
- Borrar un grupo no borra sus perfiles: quedan con su operador.

### Cuentas de redes

El botón con la llave de cada perfil abre **Cuentas**: las cuentas que usa ese perfil en Facebook, Instagram, TikTok, X, Gmail y Hotmail/Outlook (usuario, contraseña y secreto 2FA).

- Al pasar el mouse sobre el nombre de un perfil (o al enfocarlo con el teclado) aparecen sus cuentas: sitio, usuario y si tiene 2FA. Sin cuentas no aparece nada.
- Un perfil detenido con cuentas tiene un triángulo a la derecha de **Abrir**: su menú **Abrir con una cuenta** abre el perfil y, en cuanto está listo, inicia sesión con la cuenta elegida (igual que *Iniciar sesión* en Cuentas).
- Quien ve el perfil (su operador, los miembros de su grupo y los admins) ve y edita sus cuentas. Las claves personales de MCP y del agente no tienen acceso.
- **Código 2FA:** se calcula en el hub con el secreto guardado (la clave base32 que muestra el sitio al activar una app de autenticación) y se copia con un clic.
- **Las credenciales solo se usan cuando se piden** (*Iniciar sesión* o *Abrir con una cuenta*). *Abrir* a secas, la importación desde AdsPower y las cookies importadas no las tocan: el perfil abre con la sesión que ya tenía.
- **Iniciar sesión:** la comprobación se hace en una pestaña nueva, así que las pestañas del perfil no cambian. Con el perfil abierto, el agente de la PC abre la página de login y rellena usuario, contraseña y, si el sitio lo pide, el código 2FA. Si el perfil ya tiene la sesión iniciada, el sitio lo saca de su página de login: no se escribe nada, esa pestaña se cierra y avisa "La sesión ya estaba iniciada". Si aparece un captcha u otra verificación, o el sitio cambió su página, se detiene y el operador termina a mano. Google a veces rechaza navegadores automatizados.
- Se guardan cifradas en `accounts.json`, aparte de `profiles.json`, y no viajan en las exportaciones ZIP ni en los datos que el agente descarga. La clave es `FOXPROFILE_ACCOUNTS_KEY` o, si no está definida, `accounts.key` junto al archivo. **En producción defina `FOXPROFILE_ACCOUNTS_KEY`** (genérela con `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`) como secreto del despliegue, así la clave no queda en el volumen `/data` junto a las cuentas. Si la clave se pierde o cambia, las cuentas no se pueden leer y el hub no toca el archivo.

### Extensiones

**Configuración › Extensiones** (solo admins) guarda las extensiones que cargan los perfiles: de Chrome (`.crx`, `.zip`, o un enlace o ID de la Chrome Web Store) para los perfiles con engine Chrome, y complementos de Firefox (`.xpi`) para Camoufox.

- **Dónde se aplica:** a todos los perfiles de su engine, a los perfiles de ciertos grupos o a ciertos perfiles. Se suman (las globales + las del grupo del perfil + las suyas), y cualquier perfil se puede **excluir**. Un perfil abierto carga el cambio la próxima vez que se abra.
- **En el agente:** la orden de abrir un perfil lleva la lista de sus extensiones; el agente baja cada versión una sola vez del hub (`GET /api/v1/extensions/{id}/file`), comprueba su SHA-256 y la guarda desempaquetada en `extensions/unpacked/` de su carpeta de datos.
- **Mismo ID en todas las PCs:** al guardarla, FoxProfile fija el ID de la extensión (una `key` en el manifest de Chrome, un ID de gecko en el de Firefox), así que lo que la extensión guarda en el perfil, como sus sesiones y ajustes, viaja con el perfil a la otra PC. Volver a subir la misma extensión la actualiza y conserva dónde se aplica.
- **Chrome Web Store:** al pulsar **Añadir de la tienda**, el hub descarga el `.crx` de los servidores de Google; no hay otras conexiones.
- Se guardan en `extensions.json` y `extensions/` (`FOXPROFILE_EXTENSIONS_FILE`, `FOXPROFILE_EXTENSIONS_DIR`; en Docker, dentro de `/data`).

### Idioma

El panel arranca en español; cada usuario puede cambiarlo en **Settings → General** (Español, English, Tiếng Việt), y los mensajes de error del servidor siguen ese idioma. `FOXPROFILE_LANG=es` en el `.env` del hub fija el idioma de los agentes de todas las PCs (salvo que una PC defina su propio `FOXPROFILE_LANG`).

## 3. Instalar el agente en cada PC

### Windows: instalador MSI (recomendado)

`FoxProfileAgent-<versión>.msi` trae todo lo necesario (Python y el navegador del motor Chrome incluidos), así que la PC no necesita nada instalado. Se descarga de los artefactos del workflow *Agent installers* en GitHub Actions, o se arma con `installer/windows/build-msi.sh` (Linux/macOS con `uv` y `msitools`).

- **Hub fijo por build (dev / prod), obligatorio:** `HUB_URL=https://hub.example.com installer/windows/build-msi.sh` (igual con `build-pkg.sh`) deja esa URL dentro del instalador, y el agente se conecta ahí sin preguntar; sin una URL `http(s)://` el build se detiene. En el workflow sale del campo *hub_url* al lanzarlo a mano o, si no, de la variable del repositorio `AGENT_HUB_URL`. `FOXPROFILE_HUB_URL` en el `.env` del usuario o `--hub` siguen teniendo prioridad.
- **Versión de los instaladores:** el agente lleva su propia versión, independiente de la del panel: `3.0.N`, donde `N` cuenta los commits que cambiaron lo que empaquetan los instaladores (`src/`, `chrome_engine/`, `installer/`, `requirements.txt`), uno más si hay cambios sin commitear ahí (`installer/agent-version.sh`; `AGENT_VERSION=x.y.z` la fija a mano). Va en el nombre del archivo y la lista de *Agentes* muestra la de cada PC. La base está en `installer/AGENT_VERSION`; tiene que quedar siempre por encima de lo ya instalado (2.3.1 fue la última tomada del panel), porque un MSI no instala una versión menor.
- **Agente dev (para probar varios ambientes):** `AGENT_CHANNEL=dev installer/windows/build-msi.sh` (igual con `build-pkg.sh`, o *channel = dev* en el workflow) genera `FoxProfileAgent-<versión>-dev.msi` / `-dev-macos.pkg`. `HUB_URL` es opcional y solo marca el hub inicial (sin ella, el primer arranque pide la URL). Su menú de la bandeja tiene **Cambiar hub…**: abre la página de la URL con el hub actual, se escribe otro (dev, staging, prod) y se autoriza ahí; los navegadores abiertos se cierran y sincronizan con el hub anterior antes de cambiar. Recuerda el último hub en el que inició sesión. Se instala en el mismo lugar que el agente normal y lo reemplaza. Como el agente normal, **sigue el código del hub al que está conectado**: conectado al hub dev, que se despliega desde la rama `dev`, recibe cada cambio que entra en `dev` (ver *Hub dev*). Cuando cambian las librerías, instala solo el **build dev** que el hub ofrece en *Ajustes › Agentes* (filas «Windows · build dev» / «macOS · build dev», solo admin; se guardan aparte, en `installers/windows-dev/` y `macos-dev/`, o con S3 bajo ese mismo nombre), nunca el de producción. Sin build dev subido, solo avisa. Si el agente ya probó ese instalador, *Actualizar ahora* en la lista de agentes se lo vuelve a ofrecer tras subir uno nuevo. El agente ejecutado desde el código fuente (`python -m src.agent`) nunca se actualiza.

- Instalar con doble clic (pide permisos de administrador), o sin preguntas: `msiexec /i FoxProfileAgent-<versión>.msi /qn`.
- Al terminar una instalación con doble clic el agente arranca enseguida (una instalación silenciosa `/qn` lo deja para el siguiente inicio de sesión). Después arranca solo **cada vez que un usuario inicia sesión en Windows**, sin ventana de consola: queda como icono del zorro en la bandeja del sistema. También está en el menú Inicio como *FoxProfile Agent*.
- La primera vez descarga Camoufox (~1.3 GB; el icono muestra el porcentaje y avisa con una notificación cuando está listo) mientras abre el navegador para iniciar sesión, las dos cosas a la vez (ver [Inicio de sesión del agente](#inicio-de-sesión-del-agente)). Si el hub no responde (por ejemplo, la red todavía no está lista), reintenta cada 10 segundos.
- Los datos de cada usuario de Windows quedan en `%LOCALAPPDATA%\FoxProfile` (`.env`, `agent.json`, `logs`, copias locales de perfiles); desinstalar no los borra.
- Para actualizar, abrir el `.msi` nuevo con doble clic: detecta la versión instalada y la reemplaza (también si tiene el mismo número de versión; no instala una versión más vieja encima de una nueva). Antes de copiar archivos cierra el agente y los navegadores que tenía abiertos, sin pedir reiniciar; los datos de esos perfiles se suben al hub cuando arranca el agente nuevo. La sesión del agente se conserva.
- No es un servicio de Windows: los servicios corren sin escritorio y no podrían mostrar los navegadores al operador.

### macOS: instalador .pkg (recomendado)

`FoxProfileAgent-<versión>-macos.pkg` trae su propio Python y el navegador del motor Chrome, así que el Mac no necesita nada instalado. Requiere **Apple silicon (M1 o posterior) y macOS 15 o superior**; el instalador rechaza otros Mac (la librería que usa Camoufox para generar fingerprints no tiene versión funcional para Intel ni para macOS anteriores). Se descarga de los artefactos del workflow *Agent installers* o se arma con `installer/macos/build-pkg.sh` (en un Mac, con `uv`).

- El paquete no está firmado: la primera vez, clic derecho sobre el `.pkg` → Abrir → Abrir. Pide la contraseña de administrador.
- Instala *FoxProfile Agent* en Aplicaciones y lo arranca enseguida para el usuario actual, y luego **en cada inicio de sesión** de cualquier usuario del Mac (macOS avisa de un nuevo ítem en segundo plano). Queda como icono del zorro en la barra de menú, sin ventana ni icono en el Dock. Si se cerró con *Salir*, se vuelve a abrir desde Aplicaciones.
- La primera vez descarga Camoufox (~1.3 GB, con el porcentaje en el icono y una notificación al terminar) mientras abre el navegador para iniciar sesión (ver [Inicio de sesión del agente](#inicio-de-sesión-del-agente)).
- Los datos de cada usuario quedan en `~/Library/Application Support/FoxProfile` (`.env`, `agent.json`, `logs`, copias locales de perfiles).
- Para actualizar, abrir el `.pkg` nuevo: el instalador ofrece *Actualizar*, cierra el agente y los navegadores que tenía abiertos, reemplaza la app entera (sin dejar archivos de la versión anterior) y vuelve a arrancar el agente. Los datos de los perfiles abiertos se suben al hub cuando arranca el agente nuevo, y la sesión se conserva.
- Desinstalar (en Terminal):

  ```bash
  launchctl bootout gui/$(id -u) /Library/LaunchAgents/io.github.chienbm98.foxprofile-agent.plist
  sudo rm -rf "/Applications/FoxProfile Agent.app" /Library/LaunchAgents/io.github.chienbm98.foxprofile-agent.plist
  sudo pkgutil --forget io.github.chienbm98.foxprofile-agent
  ```

### Script (Windows y macOS)

Requisitos: Python 3.10 o superior de [python.org](https://www.python.org/downloads/) (en Windows marcar *Add python.exe to PATH*), y descargar este repositorio (git clone o ZIP de GitHub).

- **Windows:** doble clic en `foxprofile-agent.bat`.
- **macOS:** doble clic en `foxprofile-agent.command` (la primera vez: clic derecho → Abrir).

La primera ejecución instala las dependencias y descarga Camoufox (unos minutos). Después el agente sigue en segundo plano, con el icono del zorro en la bandeja (Windows) o en la barra de menú (macOS), y la ventana del script se puede cerrar. En Linux, o con `python -m src.agent --console`, el agente se queda en la terminal.

### Estado del agente en el panel

Abajo en la barra lateral del panel, cada usuario ve el estado del agente de su PC:

- **Punto relleno: conectada.** El agente está listo; si tiene perfiles abiertos, dice cuántos.
- **Anillo que pulsa: trabajando.** Una segunda línea dice en qué: descargando el navegador la primera vez (con porcentaje), actualizándose, abriendo un perfil (bajando sus datos) o guardándolo en el hub (subiéndolos). Durante la primera descarga dice "preparando el agente": todavía no puede abrir perfiles, pero ya está en marcha.
- **Anillo apagado: el agente no está en ejecución**, con el botón para descargarlo.

El agente informa estos estados al hub (`POST /hub/agent/status`) en cuanto cambian y los repite cada 10 s mientras dura la tarea. Si deja de informar durante 30 s, el panel vuelve a mostrar solo si está conectada.

### Inicio de sesión del agente

El agente no pide contraseña: abre el navegador en el panel del hub.

1. Si todavía no conoce el hub, primero muestra una página para escribir su URL, p. ej. `http://192.168.1.10:8000` (o se pasa con `--hub` / `FOXPROFILE_HUB_URL`).
2. En el panel, el operador inicia sesión. Si ya tenía la sesión abierta en ese navegador, pasa directo al paso 3.
3. La página **Autorizar el inicio de sesión en el agente** muestra la cuenta (usuario, rol, grupos, hub) y la PC que lo pide. *Autorizar* conecta el agente y cierra esa pestaña, de vuelta a la que se tenía abierta (si el navegador no deja cerrarla, muestra «Agente conectado»); mientras el agente hace su primera conexión, el estado de la PC en el panel dice «conectando con el agente…» durante un minuto como máximo. *Cambiar cuenta* cierra la sesión del panel para entrar con otro usuario; *Cancelar* no conecta nada.

El panel entrega al agente un código de un solo uso (válido 2 minutos, en la dirección de su página local `127.0.0.1`), que el agente cambia por una clave propia (no la contraseña ni la clave MCP), que se guarda en `agent.json` junto al `.env` y no caduca. Volver a autorizar ese usuario, desde esta PC u otra, reemplaza la clave anterior, y el agente que la tenía vuelve a pedir inicio de sesión.

Menú del icono:

- el estado: *Conectado como ana · hub*, *Inicia sesión para conectar*, *Sin conexión con el hub*…
- **Iniciar sesión… / Cambiar cuenta…**: repite el inicio de sesión en el navegador. Al cambiar de cuenta, los navegadores abiertos se cierran y se suben antes.
- **Abrir panel**
- **Muro de navegadores** (solo Windows): abre una ventana con todos los navegadores abiertos en esa PC, lado a lado. Cada cuadro tiene el nombre del perfil, sus pestañas (cambiar, **+** para una nueva, **×** para cerrarla; la última no se cierra, porque cerraría el navegador), barra de dirección, atrás y recargar, y la página en vivo: es la ventana real en miniatura, dibujada por el propio Windows (como la vista previa de la barra de tareas), sin capturas ni retraso, también con video, y casi sin consumo. Se trabaja dentro del cuadro: clic, **mantener presionado** (en perfiles de celular abre las reacciones de Facebook), rueda o arrastrar para desplazarse, escribir (acentos, ñ, @), Enter, flechas, Ctrl+A, Ctrl+V. **Tamaño − / +** achica o agranda los cuadros; **⤢** trae al frente la ventana real (para menús de Chrome o extensiones) y **✕** cierra el navegador del perfil, igual que *Detener* en el panel (pide confirmación y sube sus datos al hub). Un navegador minimizado lo indica y un clic lo vuelve a mostrar. Se actualiza solo al abrir o cerrar perfiles.
- **Ver logs**: abre una ventana que muestra el log del agente y sigue las líneas nuevas (se puede seleccionar y copiar).
- **Salir**: cierra los navegadores; lo que quede sin subir se sube al volver a abrir el agente.

Un agente por usuario: si el mismo usuario abre el agente en dos PCs, cada orden la recibe la primera que consulte al hub. Para trabajar los mismos perfiles desde varias PCs, cree un usuario por PC u operador y póngalos en un mismo **grupo**.

### Actualizaciones del agente (desde el panel)

Los agentes instalados con el MSI o el `.pkg` siguen solos la versión del hub: **actualizar el hub actualiza los agentes**, sin repartir instaladores.

- En cada consulta el agente le dice al hub qué código tiene. Si el hub corre otro, el agente lo descarga (`/api/v1/hub/agent/code`), lo guarda en su carpeta de datos (`agent-code/`) y se reinicia. Lo hace en cuanto no tiene perfiles abiertos, así que nadie pierde una sesión a mitad de trabajo.
- **Solo por HTTPS.** El agente no instala código ni instaladores de un hub servido por `http://` (salvo `127.0.0.1`/`localhost`, para pruebas), ni de una descarga redirigida a `http://`: cualquiera en la red podría darle su propio código. Con un hub por `http://` en la LAN todo lo demás funciona, pero cada agente avisa y hay que instalar las versiones nuevas a mano.
- Solo viaja el código (`src/` y `chrome_engine/`). Python y las librerías vienen con el instalador. Si la versión nueva necesita otras librerías (cambió `requirements.txt`), **el agente se instala el instalador nuevo él mismo**, también cuando no tiene perfiles abiertos:
  - Descarga el instalador que ofrece el panel (**Ajustes › Agentes**: hay que subir el nuevo antes) y lo ejecuta. En Windows corre el MSI con una barra de progreso (`msiexec /passive`); Windows pide permiso de administrador y, al terminar, el agente nuevo arranca solo. En macOS abre el `.pkg` en el Instalador: hay que pulsar *Instalar* y poner la contraseña de administrador; el paquete reinicia el agente.
  - Cada instalador lo ejecuta una sola vez (recuerda su nombre, tamaño y fecha en `installer-tried.txt`). Si el panel todavía ofrece el anterior, solo avisa con una notificación de que hace falta el instalador nuevo.
  - Si no puede descargarlo, avisa y se puede instalar a mano desde el panel. Cada agente busca el instalador de su sistema y canal (`prod` o `dev`).
- Si el código del agente ya coincide con el del hub, el panel compara la versión instalada con la del paquete publicado para ese sistema y canal. Cuando hay uno más nuevo, muestra su versión y permite solicitar la instalación. Los perfiles se pueden seguir abriendo mientras esa actualización sea opcional.
- **Ajustes › Agentes** en el panel:
  - Cualquier usuario descarga ahí el instalador de Windows o de macOS para un PC nuevo. La descarga no necesita sesión, así que el enlace se puede compartir.
  - Los administradores suben los instaladores (uno por sistema; el nuevo reemplaza al anterior). Sin bucket quedan en `installers/`, junto a `hub.json` (`./data/installers` con Docker); detrás de nginx, esa subida necesita el bloque `location /api/v1/hub/installers/` de [deploy/nginx-foxprofile.conf](../deploy/nginx-foxprofile.conf), porque supera el límite general de 20 MB. Con bucket, ver abajo.
  - Los administradores ven cada agente con su PC y su estado: *Al día*, *Se actualiza al cerrar sus perfiles*, *Necesita el instalador nuevo*, *Versión anterior* (instalado antes de que existieran las actualizaciones: necesita el instalador nuevo una vez) o *Corre con el script* (se actualiza con `git pull`). *Actualizar ahora* lo actualiza aunque tenga perfiles abiertos: se cierran y sus datos se suben al hub cuando arranca el agente nuevo.
- **Instaladores en un bucket S3 (RustFS, MinIO, AWS).** Con `FOXPROFILE_S3_ENDPOINT`, `FOXPROFILE_S3_BUCKET`, `FOXPROFILE_S3_ACCESS_KEY` y `FOXPROFILE_S3_SECRET_KEY` en el `.env` del hub (ver `.env.hub.example`), los instaladores se guardan en `<bucket>/fox-profiles/<entorno>/installers/windows/` y `…/installers/macos/`, donde `<entorno>` es `prod` o `dev` según `FOXPROFILE_S3_ENV` (`prod` si no se indica). FoxProfile no toca nada fuera de `fox-profiles/`, así que el bucket se puede compartir con otras apps, y un hub de pruebas con `dev` no pisa los instaladores de producción. El bucket sigue privado: el hub firma URLs temporales (prefirmadas), así que el archivo va directo entre el navegador y el bucket, sin pasar por el hub ni por nginx.
  - **Descargar**: el enlace del panel redirige a una URL firmada válida 15 minutos.
  - **Subir desde el panel**: la subida va por partes de 8 MB (multipart de S3). El hub abre la subida y firma un `PUT` por parte; el navegador sube cada parte directo al bucket y, al terminar, el hub las une y borra el instalador anterior. Si algo falla, el hub cancela la subida para que las partes no ocupen espacio. Las partes existen porque un proxy delante del bucket suele limitar el tamaño de cada petición: Cloudflare corta en 100 MB en sus planes Free y Pro, o cuando el servidor tarda más de 100 s en responder (error 524, típico de una parte grande en una conexión lenta), y lo hace sin cabeceras CORS, así que el navegador lo ve como un error de red.
  - El bucket necesita una regla **CORS** que permita `PUT` desde la dirección del panel y que **exponga `ETag`** (el navegador necesita leer el ETag de cada parte para unirlas). Sin ella el panel avisa de que el navegador no pudo subir. Ejemplo (`aws s3api put-bucket-cors --bucket foxprofile --cors-configuration file://cors.json --endpoint-url …`):

    ```json
    {"CORSRules": [{"AllowedOrigins": ["https://foxprofile.example.com"], "AllowedMethods": ["PUT"], "AllowedHeaders": ["*"], "ExposeHeaders": ["ETag"], "MaxAgeSeconds": 3600}]}
    ```

  - Si el bucket está detrás de Cloudflare, su protección contra bots puede bloquear clientes que no son navegadores (por ejemplo `curl` recibe *Attention Required*); el panel no se ve afectado.

  - **Subir con otra herramienta**: un archivo `.msi` o `.pkg` puesto en esas carpetas (por ejemplo `fox-profiles/prod/installers/windows/`) con la consola de RustFS, `mc` o `aws s3 cp` también aparece en el panel (se ofrece el más reciente). No necesita CORS.
  - Si los navegadores llegan al bucket por otra dirección que el hub (por ejemplo, el hub usa `http://rustfs:9000` dentro de Docker), poner esa dirección pública en `FOXPROFILE_S3_PUBLIC_URL`: una URL firmada solo vale para el host con el que se firmó.
  - La clave de acceso solo necesita listar, leer, escribir y borrar en ese bucket. La imagen Docker ya incluye `boto3`; fuera de Docker, `pip install -r requirements-hub.txt`.
- **Snapshots de perfiles en un bucket S3 (por ejemplo un NAS con RustFS).** Con `FOXPROFILE_SNAPSHOT_S3_ENDPOINT`, `FOXPROFILE_SNAPSHOT_S3_BUCKET`, `FOXPROFILE_SNAPSHOT_S3_ACCESS_KEY` y `FOXPROFILE_SNAPSHOT_S3_SECRET_KEY` (el bucket hay que indicarlo siempre, porque los snapshots llevan cookies; endpoint, claves y región usan la `FOXPROFILE_S3_*` equivalente si faltan), cada sync de un agente guarda la versión subida, ya comprobada (SHA-256 y cookies), en `<bucket>/fox-profiles/<entorno>/snapshots/<uid>/<fecha UTC>.zip`. El `uid` es un identificador fijo que cada perfil recibe al crearse (los existentes lo reciben al arrancar el hub) y que renombrar no cambia, así que los snapshots siguen al perfil aunque cambie de nombre. Cada objeto guarda además la configuración del perfil (nombre, proxy, sistema, engine) en sus metadatos. Con sincronización ligera solo las subidas completas (cada `FOXPROFILE_HUB_FULL_DAYS`) dejan snapshot: un paquete ligero no es el perfil. El hub solo guarda en su disco la versión actual; el bucket guarda uno por día (el último de ese día: cada snapshot nuevo reemplaza al del día actual, así que abrir y cerrar un perfil muchas veces no desplaza las versiones de días anteriores) durante los últimos `FOXPROFILE_SNAPSHOTS` días (3 por defecto; `0` los apaga), según la zona horaria del servidor (`TZ`). El botón de historial de cada fila del panel lista los snapshots, guarda uno a mano y restaura uno: el perfil debe estar cerrado, y el estado actual se sube antes como snapshot para poder deshacer. Las cuentas guardadas (`accounts.json`) nunca van en un snapshot ni cambian al restaurar. Los snapshots contienen las cookies de cada sesión: el bucket debe ser privado y la clave solo necesita listar, leer, escribir y borrar en él. Borrar un perfil no borra sus snapshots: en **Configuración › Respaldos** (solo admin) se ven todos los perfiles, agrupados por grupo del hub, con un filtro por grupo y un buscador por nombre. Cada uno muestra cuántos snapshots tiene, **Guardar snapshot** para hacer uno a mano (perfil cerrado) y **Ver snapshots** para revisar sus versiones (fecha y tamaño) y restaurar cualquiera. Los de perfiles borrados aparecen como **huérfanos**, con el nombre que tenían. Un huérfano se puede **recuperar** (vuelve como perfil, con su nombre u otro, su configuración, su `uid` y los datos del snapshot elegido, el más reciente por defecto; el admin queda como dueño) o **borrar** (elimina sus snapshots del bucket).
- **Checkpoints de cookies en el agente.** Con un perfil abierto, el agente lee cada 20 segundos las cookies de la sesión y, si cambiaron, las guarda en `checkpoints/` dentro de la carpeta del perfil y las relee del disco; al cerrarlo desde el panel (o Army) guarda una última vez del navegador todavía abierto, porque exportarlas después del cierre puede fallar mientras Chrome suelta la carpeta. Solo quedan `verified` si el SHA-256 coincide, el archivo abre, hay al menos una cookie y no son menos de la mitad del último checkpoint verificado. Si el navegador se cae, el agente se cierra o el PC se apaga (o el paquete del cierre falla o sale vacío), se sube el checkpoint verificado más reciente, y si el último no pasó la comprobación, el anterior. Los checkpoints nunca salen del PC (no van en el ZIP) y se borran con la carpeta del perfil tras subirla. La página de inicio del perfil indica cuándo las cookies vienen de un checkpoint.
- **Copia local para trabajar sin el hub.** Después de subir un perfil, el agente conserva sus datos (sin las cachés del navegador ni los checkpoints) en una carpeta de la cuenta del hub con la que se abrió: en Windows `C:\Users\<usuario>\FoxProfiles\cache\<cuenta>\<perfil>`, junto a `perfiles\<perfil>` (los abiertos o pendientes de subir), y en macOS o desde el código, `profile-cache/<cuenta>/<perfil>` en la carpeta del agente. En Windows los perfiles viven fuera de AppData, como en AdsPower: rutas cortas para las carpetas profundas de Chrome y fáciles de encontrar; `FOXPROFILE_PROFILES_ROOT` en el `.env` del agente cambia esa carpeta (por ejemplo a otro disco; una por usuario de Windows). Como el resto de la carpeta del usuario, solo él, los administradores y SYSTEM la pueden abrir, porque guarda sesiones; si no se puede crear, quedan en la carpeta del agente como antes. El menú del agente tiene **Abrir carpeta de caché**, que abre la de la cuenta conectada. Al arrancar, el agente mueve ahí lo que una versión anterior dejó en su carpeta (`camoufox_data`, `profile-cache`) o en `C:\FoxProfiles\<usuario>` (3.0.123 a 3.0.125) junto con el sello que el hub devuelve de su copia: nombres, tamaños y fechas de los archivos del paquete ligero (ver *Sincronización ligera*), que cambian con cada subida. Si el siguiente lanzamiento trae el mismo sello, la copia del hub no cambió y el perfil abre desde la local, sin descargar. Si la descarga falla por una caída del hub o de internet (no si el hub responde 4xx), abre igual desde la copia local, y la página de inicio avisa que puede ser más vieja que la del hub. Con el hub inaccesible, el menú del agente muestra **Modo sin conexión**, que abre el panel local para usar esas copias. Al cerrar, el agente reintenta la subida hasta que el hub vuelve, y el hub le asigna el perfil en cuanto lo ve abierto, si nadie más lo tenía. Las copias sin usar en 30 días se borran al arrancar el agente (también las de otras cuentas que usaron esa PC); cambiar de cuenta ya no las borra: cada cuenta ve solo las suyas y las encuentra en su siguiente inicio de sesión; si entre todas pasan de 20 GB, o al disco le quedan menos de 2 GB libres, se borran primero las que llevan más tiempo sin usarse. Las copias guardan sesiones sin cifrar en el disco del PC, igual que la carpeta de un perfil abierto.
- **Sincronización ligera (`FOXPROFILE_HUB_SYNC=light`).** Por defecto (`full`) cada apertura baja y cada cierre sube el perfil entero (sin cachés). Con `light` solo viaja el *paquete ligero*, unos pocos MB: las cookies empaquetadas (`cookies.json.gz`), el fingerprint (`fingerprint.json`, `chrome_persona.json`, `geo_locale.json`), las pestañas, `sync.json` y el almacenamiento de los sitios, que a diferencia de la base de cookies y las contraseñas de Chrome no va cifrado para cada PC: `Default/Local Storage` entero, el `IndexedDB` de cada sitio y, en Camoufox, la carpeta de cada sitio en `storage/default` (sin su caché). Una pieza de más de 25 MB (el Local Storage entero o lo de un sitio) no viaja: se queda en su PC y el hub conserva la suya. Lo demás (historial, datos de extensiones, permisos) se queda en la copia local de cada PC: al abrir, el paquete del hub se pone encima de esa copia. Una PC sin copia del perfil (la primera vez que lo abre ahí, o después de borrarse la copia) baja el perfil completo: el último respaldo completo del hub, con las cookies, el fingerprint y el almacenamiento de los sitios al día (cada subida ligera los pone al día en la copia del hub). Las herramientas de cookies del panel bajan solo el paquete ligero. Si el paquete no es el que esa PC subió, primero se vacía la base de cookies que haya (la de la copia, o la de otra PC que trae el perfil completo), para que no vuelvan sesiones cerradas en otra PC; si es el suyo, no se importa nada, porque su base es igual o más nueva. Una subida ligera reemplaza en la copia del hub solo lo que trae (cada pieza entera: nunca mezcla dos LevelDB) y conserva lo demás. Cuando la última subida completa de un perfil tiene `FOXPROFILE_HUB_FULL_DAYS` días (7 por defecto; `0` nunca), el hub lo indica al abrirlo y ese cierre sube el perfil entero, como respaldo (y snapshot). La orden `launch` lleva `sync` y `full`; `POST /hub/bundle/{name}/download?light=1` arma el paquete ligero, y el hub reconoce una subida ligera por la marca `"bundle": "light"` de su `profile.json`. Volver a `full` es seguro: la siguiente subida completa de cada perfil pone al día su copia en el hub.
- **Panel local del agente.** El agente sirve una página mínima en `http://127.0.0.1:47811/` (el siguiente puerto libre si ese está ocupado), que solo funciona en modo sin conexión: el menú del agente muestra **Modo sin conexión** únicamente mientras no puede llegar al hub, y con el hub disponible la página no lista nada ni acepta acciones y enlaza al panel del hub. Lista los profiles con copia en el PC, los abiertos y los que esperan subirse, con su estado y la fecha de su copia. **Abrir** abre un profile desde su copia y **Detener** lo cierra; al volver el hub, se sube (y si otro PC subió entretanto, queda como conflicto). Escucha solo en loopback y cada llamada lleva el token que el menú pone en la dirección (guardado en `local-panel.json`, sobrevive a las actualizaciones), además de comprobar el encabezado `Host`.
- **Conflictos de versiones.** Cada subida lleva el sello de la copia del hub de la que partió (`X-Base-Stamp`) y un id por sync (`X-Upload-Id`, el mismo en sus reintentos). Si la copia del hub cambió desde entonces (dos PCs trabajaron sobre la misma versión, por ejemplo uno sin conexión), la subida no la reemplaza: el ZIP se guarda entero en `conflicts/<uid>/` junto a `HUB_FILE` y el perfil aparece con el sello **Conflicto** en el panel hasta que un admin o el líder de su grupo elige, con el perfil cerrado, qué versión queda (la del hub o una de las guardadas); las demás se descartan. Un agente sin esos encabezados sube como antes. API: `GET /profiles/{name}/conflicts`, `POST /profiles/{name}/conflicts/resolve` (`{"keep": "hub" | <id>}`); `/hub/me` trae `conflicts`.
- **Historial de cookies.** Cada subida aceptada deja su paquete de cookies en `cookie-history/<uid>/` junto a `HUB_FILE`, con fecha, usuario, PC, origen (cierre, checkpoint o restaurado), número de cookies y sitios principales; se guardan los últimos `FOXPROFILE_COOKIE_HISTORY` (20 por defecto; `0` lo apaga). En el diálogo **Cookies y fingerprint** del perfil, quien tiene acceso al perfil ve el historial, y un admin o el líder del grupo del perfil puede **restaurar** un paquete con el perfil cerrado: pasa a ser el `cookies.json.gz` de la copia del hub y la siguiente apertura lo carga. Un paquete con menos de la mitad de cookies que el anterior se marca. Borrar el perfil borra su historial. API: `GET /profiles/{name}/cookie-history`, `POST /profiles/{name}/cookie-history/{id}/restore`.
- Instalar un instalador más nuevo encima vuelve a usar su propio código, hasta que el hub mande uno distinto.
- El agente ejecuta el código que le da el hub. Quien controle el hub controla los agentes, así que conviene protegerlo como un servidor de despliegue (HTTPS, contraseñas fuertes).

### Importar desde AdsPower

*Importar desde AdsPower* (Ajustes del panel) lee el AdsPower del PC de quien lo usa a través de su agente, porque el hub no puede llegar a él: el agente debe estar conectado y AdsPower abierto con la API local activada. Los perfiles se crean en el hub con su dueño y su persona Android, y las cookies se cargan en ese mismo PC. La lista se agrupa por grupo de AdsPower, con el recuento de importados, pendientes y errores de cada uno, y cada perfil entra al grupo del hub con ese nombre: si no existe, lo crea un admin al importar; un operador solo puede llenar grupos de los que es líder. Los nombres se reducen a letras, números, `-` y `_` ("Ventas México" pasa a `Ventas-Mexico`). Reimportar coloca en su grupo también los perfiles importados antes. La cuenta de plataforma del perfil de AdsPower (usuario, contraseña y clave 2FA) pasa a sus **Cuentas** cuando el sitio es Facebook, Instagram, TikTok, X, Google u Outlook/Hotmail; si es otro sitio, el resultado lo avisa. Reimportar no toca las cuentas de un perfil que ya existe. Con **Reimportar los que ya existen (actualiza sus cookies)** marcado, los perfiles que ya están en el hub también se pueden seleccionar: se vuelven a leer sus cookies de AdsPower en el PC de quien importa y se combinan con las del perfil (las de AdsPower reemplazan a las del mismo nombre y dominio). Nada más cambia: proxy, cuentas, fingerprint y datos del navegador quedan igual. Solo se reimportan perfiles que el usuario ve y que están cerrados. Detalles de lo que se migra en el [README](../README.md#migrating-from-adspower).

## Problemas frecuentes

| Síntoma | Causa / solución |
|---|---|
| "Your PC is not connected" al abrir | El agente no está corriendo en la PC de ese usuario, o no alcanza al hub (firewall, IP). |
| Perfil queda "Running" y la PC se apagó | Pulsar *Stop*: con el agente desconectado el hub libera el perfil al instante. Se conserva la última versión subida. |
| El agente se cerró con un navegador abierto | Al volver a abrir el agente sube automáticamente lo que quedó pendiente. |
| El agente vuelve a abrir el navegador pidiendo autorización | Su clave ya no vale: se autorizó ese usuario en otra PC o se cambió la clave. Autorice de nuevo. |
| "hub refused the upload (409)" en el agente | Otro operador abrió el perfil mientras tanto; la copia local queda en `camoufox_data/<perfil>` para recuperarla a mano. |

## Seguridad

- El panel va por HTTP dentro de la LAN: las contraseñas de la plataforma viajan sin cifrar hasta el hub. Si la red no es de confianza, ponga el hub detrás de HTTPS (nginx, ver [DEPLOY.md](DEPLOY.md)).
- Los perfiles contienen sesiones iniciadas (cookies). `./data` y las copias de seguridad deben tratarse como credenciales.
- `accounts.json` guarda contraseñas y secretos 2FA cifrados; su clave (`FOXPROFILE_ACCOUNTS_KEY`) debe vivir fuera de `./data` y de sus copias.
- Los agentes instalados ejecutan el código que reciben del hub (ver [Actualizaciones del agente](#actualizaciones-del-agente-desde-el-panel)): un hub comprometido llega a todas las PCs. Por eso solo se actualizan desde un hub en HTTPS; el código todavía no va firmado, así que el servidor del hub debe protegerse como el de un despliegue.
- `agent.json` contiene la clave del agente: quien la copie puede actuar como ese operador. Para revocarla, autorice de nuevo el agente.
- **Baja de un operador.** Quitarle el permiso en la plataforma impide que vuelva a iniciar sesión, pero sus claves (MCP `fpk_…`, agente) no caducan y el hub no las vuelve a consultar con la plataforma. Bórrelo también en **Ajustes › Usuarios** del panel: eso revoca sus claves y sus sesiones.
- Un agente solo puede devolver los datos de un perfil que tiene abierto o que fue el último en abrir, y como máximo `FOXPROFILE_HUB_MAX_BUNDLE_MB` (4096 MB por defecto) por subida. Cada pieza lleva `X-Bundle-Size` (el tamaño del ZIP entero), así que el hub rechaza (413) uno demasiado grande en su primera pieza. Entonces el agente sube en su lugar el paquete ligero (cookies, fingerprint y almacenamiento de los sitios; ver *Sincronización ligera*) y lo demás se queda en esa PC. El hub lo anota (`hub_too_big` en el `sync.json` de su copia) y abre ese perfil en modo ligero, aunque `FOXPROFILE_HUB_SYNC=full`, hasta que toca de nuevo la subida completa (`FOXPROFILE_HUB_FULL_DAYS`, mínimo 1 día); una subida completa que sí cabe lo quita. Si ni el paquete ligero cabe, el agente deja de intentar, guarda su copia y avisa en su consola.
- `FOXPROFILE_API_TOKEN` sigue funcionando como clave de administrador para scripts (`Authorization: Bearer <token>`), también si la plataforma de identidad está caída. Cambiarlo cierra todas las sesiones.

## Panel de Army

Army (`/perfiles-users` y `/perfiles-admin`) abre los perfiles en nombre de cada usuario con una clave propia de ese usuario, nunca con `FOXPROFILE_API_TOKEN`:

1. En Army, el usuario pulsa *Vincular con Fox*. El back de Army firma un token corto (HS256, 10 minutos, audiencia `foxprofile`) con `FOXPROFILE_ARMY_SECRET`: correo, nombre, permisos, un `state` de un solo uso y `cb`, la dirección del callback de **ese** back. Abre el panel del hub en `#army=<token>`.
2. El panel lo cambia por una sesión en `POST /hub/army-login`, sin pedir contraseña: Army ya la comprobó, y los permisos del token deciden el rol igual que en un inicio de sesión normal. Cada token sirve una sola vez. Si el panel ya tenía sesión con otra cuenta, muestra *¿Ese no eres tú?* con *Cerrar sesión y continuar como …*.
3. Al pulsar *Autorizar*, el panel crea una clave `army_key` (`POST /hub/me/army-key`, separada de la de MCP y la del agente) y la envía por POST, con el `state`, a `cb`. Como esa dirección va firmada, un enlace armado no puede mandar la clave a otro lado, y cada ambiente de Army (local, stage, prod) vuelve al suyo.
4. Army comprueba el `state` y que la clave sea de ese mismo correo, y la guarda cifrada.

Con esa clave Army también lee `GET /accounts` (red y usuario de las cuentas de cada perfil que ve, sin contraseña ni 2FA) para mostrarlas en sus tarjetas, y pide *Iniciar sesión* en una de ellas (`POST /profiles/{name}/accounts/{id}/login`): el hub llena el formulario de ese sitio en el perfil abierto, con la contraseña y el código 2FA, sin que ninguno salga del hub y su agente. Las demás rutas de cuentas (ver la contraseña o el 2FA, crear, editar o borrar cuentas) siguen cerradas a toda clave personal, la de Army incluida.

Los estados que Army pone a los perfiles (Inhabilitado, Suspendido, Revisión, Código) también frenan al hub: Army manda cada cambio, y la lista completa cada 5 minutos, a `POST /hub/army-statuses` (firmado con HMAC-SHA256 del cuerpo y `FOXPROFILE_ARMY_SECRET`, cabecera `X-Army-Signature`; el hub guarda la copia en `army_status.json`). La lista completa reemplaza la copia, salvo los cambios que llegaron solos en los últimos 30 segundos: Army la leyó de su base un momento antes y podría deshacerlos (sin esto, un perfil recién liberado podía quedar bloqueado en Fox, o uno recién marcado libre, hasta la siguiente lista). Quien no es admin no puede abrir un perfil con estado desde ningún lado (panel de Fox, MCP o Army). Si el estado trae `redes` (por ejemplo `["facebook"]`), en cambio, el perfil sí se abre y solo esas redes quedan cerradas dentro del navegador (`services/browser/netblock.py`): sus páginas, con subdominios, Messenger para Facebook, redirecciones, el botón Atrás y ventanas emergentes, muestran por qué en lugar de cargar, y las demás redes funcionan normal. Un reporte del navegador más nuevo que el estado de Army cierra solo su red. El hub manda la lista al arrancar el navegador (en los detalles del lanzamiento) y, si cambia con el perfil abierto, con la acción de control `block`: las pestañas de una red recién cerrada se cierran y una pestaña dice por qué. Mientras haya una red cerrada ese navegador va sin caché HTTP (lo apaga el enrutado de Playwright). En el panel de Fox su botón **Abrir** sale deshabilitado y dice por qué (`GET /profiles` trae `blocked` con ese estado, solo para quien no es admin). Al abrir varios a la vez, el panel se salta los que tienen estado y al final dice cuáles fueron y en qué estado están. Si el perfil ya estaba abierto por alguien que no es admin cuando Army le pone un estado (de no tener a tener uno), el hub lo detiene una vez, como el botón **Detener**: el agente lo sube y lo suelta. Un admin que lo tenga abierto lo conserva, y a un admin no se le cierra ninguna red. Lo libera un admin quitándole el estado en Army.

Sin `FOXPROFILE_ARMY_SECRET` la vinculación está apagada. Quien tiene el secreto puede abrir sesión como cualquiera en el hub: cada hub lleva el suyo (dev ≠ prod) y solo lo conocen los back de Army que deben poder vincularse con él. Para asignar perfiles a quien todavía no entró al hub, un admin crea la cuenta con `PUT /hub/users/{correo}` (si ya existe, conserva su rol).

## Visor remoto, cookies y MCP

Todo se ejecuta en la PC del operador; el hub solo reenvía las órdenes a su agente.

- **Check proxy / Check IP** se ejecutan en la PC del operador a través de su agente, igual que los navegadores. Así funcionan proxies que solo esa PC alcanza (por ejemplo, direcciones de Tailscale); sin el agente conectado, el panel lo avisa.
- **Visor remoto** (icono de monitor): ver y controlar un perfil abierto desde el panel. El admin puede ver los perfiles de cualquier operador; la acción ocurre en la PC de quien lo tiene abierto.
- **Cookies** (icono de galleta, con el perfil detenido): exportar JSON / cookies.txt o importar. El agente de quien lo pide descarga el perfil, lee o escribe las cookies con Camoufox y, al importar, lo sube de nuevo. Requiere que ese agente esté conectado.
- **MCP** (Claude, Cursor, VS Code): en *Connect AI (MCP)* pulse *Create my personal key*. La clave se muestra una sola vez y reemplaza la anterior. Un asistente con esa clave ve solo sus perfiles y los abre en su PC. La clave no caduca: trátela como una contraseña y regenérela si se filtra.

## Limitaciones actuales

Exportar/importar ZIP por ruta del servidor no está disponible en modo hub. Los datos se transfieren completos (sin caché del navegador) en cada apertura y cierre. El visor envía cada captura a través del hub (unos cientos de KB cada 2 s).
