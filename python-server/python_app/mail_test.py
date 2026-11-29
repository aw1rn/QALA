"""Почтаны тексеру / Проверка почты QALA.

Запуск: QALA-mail-test.bat (Windows) или  python python_app/mail_test.py [кому@почта]
Читает .env, отправляет тестовое письмо и понятно объясняет ошибку.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
ENV = HERE.parent / ".env"


def load_env() -> None:
    if not ENV.is_file():
        return
    for line in ENV.read_text("utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main() -> int:
    load_env()
    import qala_system as qs  # noqa: PLC0415

    user = os.environ.get("SMTP_USER", "")
    print(f"Файл настроек: {ENV}")
    print(f"SMTP: {os.environ.get('SMTP_HOST') or '—'}:{os.environ.get('SMTP_PORT') or '465'}  отправитель: {user or '—'}")
    if not qs.smtp_configured():
        print("\n[!] Почта не настроена: заполните SMTP_HOST, SMTP_USER и SMTP_PASS в файле .env")
        print("    Gmail: SMTP_PASS — это «пароль приложения» (16 букв), а не обычный пароль.")
        print("    Создать: myaccount.google.com/apppasswords (нужна двухэтапная аутентификация).")
        return 1
    to = sys.argv[1] if len(sys.argv) > 1 else user
    print(f"Отправляю тестовое письмо на {to} ...")
    try:
        qs.send_mail(
            to, "QALA — тест почты / пошта тексерісі", "Почта QALA работает. QALA поштасы жұмыс істейді. ✅",
            html_body=qs.reset_email_html("QALA", "123456"),
        )
    except qs.SmtpError as e:
        print(f"\n[X] Ошибка: {e}")
        if "EAUTH" in str(e):
            print("    Проверьте SMTP_USER и пароль приложения (без пробелов). Обычный пароль Gmail не подходит.")
        return 2
    print("\n[OK] Письмо отправлено! Проверьте входящие (и папку «Спам»).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
