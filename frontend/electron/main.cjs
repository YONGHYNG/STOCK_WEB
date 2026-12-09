const { app, BrowserWindow } = require('electron')
const quantUrl = 'http://127.0.0.1:8010'

function createWindow() {
  const window = new BrowserWindow({
    width: 1280,
    height: 860,
    minWidth: 420,
    minHeight: 640,
    backgroundColor: '#f3f5f3',
    autoHideMenuBar: true,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
    },
  })

  window.loadURL(quantUrl).catch(() => {
    if (window.isDestroyed()) return
    const fallback = '<!doctype html><meta charset="utf-8"><title>Bitget 퀀트 거래실</title>' +
      '<main style="font:16px system-ui;margin:48px"><h1>퀀트 서버에 연결할 수 없습니다</h1>' +
      '<p>프로젝트에서 Start-Trading-AI.bat을 실행한 뒤 다시 연결하세요.</p>' +
      '<p><a href="http://127.0.0.1:8010">퀀트 거래실 다시 연결</a></p></main>'
    window.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(fallback)).catch(console.error)
  })
}

app.whenReady().then(() => {
  createWindow()
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow()
  })
})

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})
