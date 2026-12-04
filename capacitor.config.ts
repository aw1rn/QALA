const config = {
  appId: 'kz.qala.app',
  appName: 'QALA',
  webDir: 'dist',
  bundledWebRuntime: false,
  // Нативті қосымшада веб-интерфейс құрылғының ІШІНДЕ істейтін Python серверінен
  // (127.0.0.1:3000) жүктеледі — MainActivity оны іске қосады да, порт дайын болғанша күтеді.
  server: {
    url: 'http://127.0.0.1:3000',
    cleartext: true,
    androidScheme: 'http',
    allowNavigation: ['*'],
  },
  android: {
    allowMixedContent: true,
  },
};

export default config;
