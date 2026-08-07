

# DeepSeek Free API

**API compatible con OpenAI gratuito a través de DeepSeek.**  
Sin claves API, sin registro, sin pagos.  
Solo se necesita una cuenta de DeepSeek (el registro es gratuito).

## Cómo funciona

El servicio abre una ventana del navegador → inicias sesión en DeepSeek → guarda las cookies + el token → hace proxy de las solicitudes a la API de DeepSeek en formato OpenAI.

**Compatible con cualquier herramienta:** Cursor, Continue.dev, Open Interpreter, Aider, OpenCode, Claude Code, scripts personalizados, todo lo que soporte la API de OpenAI.

---

## Inicio rápido

### 1. Instalación

```bash
git clone <ссылка_на_репо> deepseek-free-api
cd deepseek-free-api
npm install                # instalará Playwright y Chromium
```

> Se requiere Node.js 18+ (descargar: https://nodejs.org)

### 2. Obtener una sesión de DeepSeek (elige una opción)

**Opción A — desde tu Chrome (recomendado)**
Si ya has iniciado sesión en DeepSeek en tu Chrome, simplemente conéctate:

```bash
# 1. Cierra Chrome completamente
# 2. Reinicia Chrome con la bandera remote-debugging:
google-chrome --remote-debugging-port=9222
# (Windows: "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222)
# (macOS: open -a "Google Chrome" --args --remote-debugging-port=9222)

# 3. Abre https://chat.deepseek.com e inicia sesión (si aún no lo has hecho)
# 4. Ejecuta la conexión:
node server.mjs --connect
```

El script se conectará a tu Chrome, encontrará la sesión de DeepSeek y la guardará.

**Opción B — inicio de sesión mediante una ventana nueva (Playwright)**

```bash
node server.mjs --login
```

Se abrirá una ventana del navegador independiente. Inicia sesión en DeepSeek de cualquier manera. La ventana se cerrará automáticamente.

**Opción C — importación manual (¡sin Playwright!)**
Si no quieres instalar el navegador o algo sale mal:

```bash
node server.mjs --manual
```

Instrucciones paso a paso: abre DevTools → copia `userToken` desde Local Storage → exporta las cookies → importa:

```bash
node server.mjs --import cookies.json "token-copiado"
```

### 3. Ejecución

```bash
node server.mjs
```

Servidor en `http://localhost:18632`. Listo para usar.

---

## Dónde configurarlo

### OpenCode (recomendado)

En `~/.config/opencode.yaml` o `opencode.json`:

```yaml
model: deepseek-chat
provider:
  id: deepseek-free
  url: http://localhost:18632/v1
  key: sk-dummy
```

O mediante la CLI de `opencode`:

```bash
opencode model set deepseek-chat
opencode provider set http://localhost:18632/v1 --key sk-dummy
```

### Cursor

Settings → Models → Add Custom Model:
- **Name:** `deepseek-chat`
- **Endpoint:** `http://localhost:18632/v1`
- **Key:** cualquier valor (por ejemplo `sk-dummy`)

### Continue.dev (`~/.continue/config.json`)

```json
{
  "models": [{
    "title": "DeepSeek Free",
    "provider": "openai",
    "model": "deepseek-chat",
    "apiBase": "http://localhost:18632/v1",
    "apiKey": "sk-dummy"
  }]
}
```

### Aider

```bash
aider --model openai/deepseek-chat --openai-api-base http://localhost:18632/v1 --openai-api-key sk-dummy
```

### Claude Code

```bash
export ANTHROPIC_BASE_URL=http://localhost:18632/v1
export ANTHROPIC_API_KEY=sk-dummy
claude
```

### curl (para probar)

```bash
curl http://localhost:18632/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-chat","messages":[{"role":"user","content":"Привет! Как дела?"}],"stream":false}'
```

---

## Modelos

| ID | Descripción |
|---|---|
| `deepseek-chat` | DeepSeek V3 / V4 (chat normal) |
| `deepseek-reasoner` | DeepSeek R1 (con razonamiento) |
| `deepseek-r1` | Alias de deepseek-reasoner |

---

## Comandos

```bash
node server.mjs              # Iniciar el servidor
node server.mjs 8080         # En otro puerto
node server.mjs --help       # Todos los comandos

# Obtener sesión:
node server.mjs --connect    # Desde tu Chrome (vía CDP)
node server.mjs --login      # Mediante una ventana nueva de Playwright
node server.mjs --manual     # Instrucciones para exportación manual
node server.mjs --import cookies.json "токен"  # Importación manual
```

---

## Si la autenticación expiró

La sesión de DeepSeek dura varios días. Si el servidor comienza a mostrar errores de autenticación, simplemente vuelve a iniciar sesión:

```bash
node server.mjs --login
node server.mjs
```

---

## Requisitos

- **Node.js** 18 o superior
- **Google Chrome** o Chromium (se instala automáticamente con `npm install`)
- **Cuenta de DeepSeek** — registro en https://chat.deepseek.com (gratuito, correo + contraseña)

---

## Limitaciones

- DeepSeek tiene límites en la cantidad de solicitudes por sesión (~20-30 por minuto)
- No todas las funciones de la API de DeepSeek están disponibles a través del formato web (búsqueda, archivos)
- La sesión debe renovarse periódicamente (una vez cada pocos días)
