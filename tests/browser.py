"""Optional UI verification with Playwright + installed Chromium, default demo config."""

import os
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM"), args=["--no-sandbox"])
    p = browser.new_page(viewport={"width": 1300, "height": 920})
    p.set_default_timeout(12000)
    p.on("pageerror", lambda error: print(error))

    def click(name):
        p.get_by_role("button", name=name, exact=True).click()

    def shot(name):
        if os.getenv("SNAPSHOTS"):
            p.screenshot(path=os.path.join(os.environ["SNAPSHOTS"], name + ".png"))

    try:
        p.goto(os.getenv("BASE_URL", "http://127.0.0.1:8080"))
        p.get_by_text("Создать аккаунт").wait_for()
        shot("login")
        click("Создать аккаунт")
        p.locator("input[type=email]").fill(f"ui-{uuid4()}@example.org")
        p.locator("input[type=password]").fill(str(uuid4()))
        click("Зарегистрироваться")
        expect(p.locator(".balance strong")).to_have_text("$0.00")
        click("Пополнить")
        p.locator("select").select_option("normal")
        click("Подтвердить оплату")
        p.get_by_text("Вернуться в магазин").click()
        expect(p.locator(".balance strong")).to_have_text("$100.00")
        click("Новый заказ")
        p.get_by_placeholder("Например, рюкзак").fill("Рюкзак")
        p.get_by_label("Сумма в долларах").last.fill("80")
        click("Оформить заказ")
        click("Оплатить $80.00")
        expect(p.locator(".balance strong")).to_have_text("$20.00")
        click("Закрыть")
        click("Операции")
        expect(p.locator(".history .line")).to_have_count(2)
        shot("wallet")
        p.set_viewport_size({"width": 390, "height": 844})
        shot("mobile")
        assert p.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        p.set_viewport_size({"width": 1300, "height": 920})
        p.get_by_label("Сумма в долларах").fill("80")
        click("Пополнить")
        p.locator("select").select_option("dropped")
        click("Подтвердить оплату")
        p.get_by_text("Вернуться в магазин").click()
        expect(p.locator(".balance strong")).to_have_text("$100.00",timeout=45000)
        expect(p.locator(".history")).to_contain_text("Восстановлено")
        click("Заказы")
        click("Оплатить два заказа по $80")
        expect(p.locator(".balance strong")).to_have_text("$20.00")
        expect(p.locator(".history")).to_contain_text("Недостаточно средств")
        expect(p.locator(".history .line")).to_have_count(3)
        shot("fifo")
        print("OK browser dropped + repair + concurrent FIFO")
        click("Выйти")
        click("Администратор")
        click("Войти")
        p.get_by_text("Сверка платежей", exact=True).wait_for()
        click("Сверки")
        p.locator(".history .line").first.wait_for()
        shot("admin")
        print("OK browser register, credit, pay, history, mobile, admin")
    except Exception:
        shot("error")
        print(p.locator("body").inner_text()[:700])
        raise
    finally:
        browser.close()
