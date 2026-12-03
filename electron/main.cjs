// QALA Desktop (Windows EXE) — Electron қабығы.
// Python серверін (stdlib ғана) қосымшаның ІШІНДЕ іске қосады да, терезе
// http://127.0.0.1:<port> мекенжайын жүктейді. Карта/мекенжай деректері (QalaKarta)
// қосулы — десктопта жады жеткілікті.
const { app, BrowserWindow, shell, session } = require('electron');
const { spawn } = require('node:child_process');
const net = require('node:net');
const path = require('node:path');
const fs = require('node:fs');

const isDev = !app.isPackaged;
// Пакеттелген қосымшада ресурстар process.resourcesPath ішінде; әзірлеуде — репо түбірі.
const resDir = isDev ? path.join(__dirname, '..') : process.resourcesPath;
const pyServerDir = path.join(resDir, 'python-server');

let pyProc = null;
let win = null;
let serverPort = 3131;

function findFreePort() {
  return new Promise((resolve) => {
    const srv = net.createServer();
    srv.listen(0, '127.0.0.1', () => {
      const p = srv.address().port;
      srv.close(() => resolve(p));
    });
    srv.on('error', () => resolve(3131));
  });
}

function pythonExe() {
  // Windows: бумамен бірге келетін embeddable Python; болмаса жүйелік python.
  const bundled = path.join(resDir, 'python', process.platform === 'win32' ? 'python.exe' : 'bin/python3');
  if (fs.existsSync(bundled)) return bundled;
  return process.platform === 'win32' ? 'python' : 'python3';
}

function startPython() {
  const dataDir = path.join(app.getPath('userData'), 'data');
  fs.mkdirSync(dataDir, { recursive: true });
  const env = {
    ...process.env,
    HOST: '127.0.0.1',
    PORT: String(serverPort),
    QALA_ROOT_DIR: pyServerDir,
    QALA_DATA_DIR: dataDir,
    QALA_ENABLE_QALAKARTA: '1', // десктопта жады жеткілікті — карта/мекенжай қосулы
    QALA_NO_BROWSER: '1',
    PYTHONUNBUFFERED: '1',
    PYTHONIOENCODING: 'utf-8',
  };
  const script = path.join(pyServerDir, 'python_app', 'server.py');
  pyProc = spawn(pythonExe(), [script], { cwd: pyServerDir, env });
  pyProc.stdout.on('data', (d) => process.stdout.write('[py] ' + d));
  pyProc.stderr.on('data', (d) => process.stderr.write('[py] ' + d));
  pyProc.on('exit', (code) => console.log('[py] exited', code));
}

function waitForServer(timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  return new Promise((resolve) => {
    const tick = () => {
      const sock = net.connect(serverPort, '127.0.0.1');
      sock.on('connect', () => { sock.destroy(); resolve(true); });
      sock.on('error', () => {
        sock.destroy();
        if (Date.now() > deadline) return resolve(false);
        setTimeout(tick, 300);
      });
    };
    tick();
  });
}

async function createWindow() {
  win = new BrowserWindow({
    width: 1200,
    height: 820,
    minWidth: 380,
    backgroundColor: '#14100c',
    title: 'QALA',
    webPreferences: { contextIsolation: true },
  });
  // Сыртқы сілтемелер жүйелік браузерде ашылады
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (!url.startsWith(`http://127.0.0.1:${serverPort}`)) {
      shell.openExternal(url);
      return { action: 'deny' };
    }
    return { action: 'allow' };
  });
  await win.loadURL(`http://127.0.0.1:${serverPort}/`);
}

app.whenReady().then(async () => {
  // Геолокацияны (және медиа) рұқсат етеміз. ПК-де GPS болмаса, қосымша
  // серверден (IP бойынша) орынды анықтайды — сол бәрібір істейді.
  try {
    session.defaultSession.setPermissionRequestHandler((_wc, permission, cb) => {
      cb(true);
    });
  } catch {
    /* ignore */
  }
  serverPort = await findFreePort();
  startPython();
  const ok = await waitForServer(40000);
  if (!ok) console.error('QALA Python-сервер уақытында іске қосылмады');
  await createWindow();
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
});

function stopPython() {
  if (pyProc && !pyProc.killed) {
    try { pyProc.kill(); } catch { /* ignore */ }
    pyProc = null;
  }
}

app.on('window-all-closed', () => {
  stopPython();
  if (process.platform !== 'darwin') app.quit();
});
app.on('before-quit', stopPython);
app.on('quit', stopPython);
