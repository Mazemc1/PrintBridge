# PrintBridge
Сайт-очередь печати: загрузка документов (PDF/Word/Excel/фото) -> конвертация в PDF -> агент на ПК с принтером печатает.

## Деплой сервера (бесплатно, Render)
1. render.com -> New -> Blueprint -> выбери репозиторий PrintBridge.
2. Задай env: ADMIN_PASSWORD, UPLOAD_PIN, AGENT_TOKEN (ADMIN_EMAIL уже mz8787@yandex.ru).
3. Deploy. Получишь URL вида https://printbridge.onrender.com.

## Установка на ПК с принтером (Canon MF4370dn)
1. Установи драйвер Canon (если ещё не стоит).
2. Скачай PrintAgent.exe: Actions -> Build PrintAgent exe -> последний запуск -> Artifacts -> PrintAgent.
3. Положи рядом portable SumatraPDF.exe (sumatrapdfreader.org).
4. Создай config.json из config.example.json: впиши server=URL Render, token=AGENT_TOKEN.
5. Запусти PrintAgent.exe. Готово: загрузки с сайта печатаются автоматически.

## Доступ
- Загрузка: PIN (UPLOAD_PIN).
- Смена PIN: /admin (email mz8787@yandex.ru + ADMIN_PASSWORD).
- Подтверждение: сайт показывает "N страниц x K копий = листов" перед печатью.
