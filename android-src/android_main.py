"""QALA серверін Android қосымшасының ішінде (Chaquopy) іске қосатын кіру нүктесі.

Java жағы (MainActivity) алдымен dist/ мен QalaKarta.zip-ті жазуға болатын қалтаға
(filesDir) көшіреді, содан кейін осы модульдің start(root_dir) функциясын жеке
ағында шақырады. Бұл функция сервердің орта айнымалыларын орнатады да, оны
127.0.0.1:3000 мекенжайында мәңгі қызмет көрсетуге жібереді.
"""
from __future__ import annotations

import os
import sys
import traceback

_STARTED = False


def start(root_dir: str, port: str = "3000") -> None:
    """Серверді бастайды. root_dir ішінде dist/, python_app/assets/, data/ болады."""
    global _STARTED
    if _STARTED:
        return
    _STARTED = True

    # Орта айнымалылары — server.py импортталғанға дейін орнатылуы керек,
    # өйткені ROOT_DIR/DATA_DIR модуль деңгейінде оқылады.
    os.environ["QALA_ROOT_DIR"] = root_dir
    os.environ["QALA_DATA_DIR"] = os.path.join(root_dir, "data")
    os.environ["PORT"] = str(port)
    os.environ["HOST"] = "127.0.0.1"
    # Құрылғыда жады жеткілікті — карта/мекенжай деректерін (QalaKarta) қосамыз,
    # сонда карта, маршрут және Qala Үй пәтерлері жұмыс істейді.
    os.environ["QALA_ENABLE_QALAKARTA"] = "1"
    # Телеграм-бот APK ішінде керек емес (ұзын polling батареяны жейді)
    os.environ.pop("TELEGRAM_BOT_TOKEN", None)

    try:
        import server  # env орнатылғаннан кейін ғана

        server.bootstrap()
        from http.server import ThreadingHTTPServer

        httpd = ThreadingHTTPServer(("127.0.0.1", int(port)), server.QalaPythonHandler)
        sys.stderr.write("QALA embedded server: listening on 127.0.0.1:%s\n" % port)
        sys.stderr.flush()
        httpd.serve_forever()
    except Exception:  # noqa: BLE001
        sys.stderr.write("QALA embedded server crashed:\n" + traceback.format_exc())
        sys.stderr.flush()
        _STARTED = False
        raise
