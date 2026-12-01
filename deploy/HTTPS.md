# HTTPS для news.sanext.ru

Конфигурация добавляет Caddy перед существующим Nginx. Caddy получает и
продлевает публичный сертификат автоматически. HTTP домена и старые HTTP-ссылки
на 38.180.114.120 перенаправляются на HTTPS с сохранением пути и параметров.
Хранилище отчётов остаётся прежним.

## Перед запуском

1. A-запись `news.sanext.ru` должна указывать на `38.180.114.120`.
   Если есть AAAA-запись, она должна указывать на рабочий IPv6 этого сервера;
   иначе удалите её. Проверьте записи в панели DNS или через `dig`.
2. Откройте TCP 80 и 443 в firewall сервера и панели хостинга:

   ```bash
   sudo ufw allow 80/tcp
   sudo ufw allow 443/tcp
   ```

3. Загрузите обновлённые файлы в `/opt/news/app`, включая каталог `deploy`.
   Сохраните серверный `.env`, не заменяйте его файлом `.env.example`.

## Настройки .env

В существующем `/opt/news/app/.env` замените соответствующие строки (не создавайте
дубли). Остальные пароли, ключи и настройки сохраните:

```dotenv
PUBLIC_HOST=news.sanext.ru
CORS_ORIGINS=https://news.sanext.ru
API_PUBLIC_URL=
FRONTEND_HTTP_BIND=127.0.0.1:8080
COMPOSE_FILE=docker-compose.yml:docker-compose.https.yml
```

`COMPOSE_FILE` использует разделитель `:` для Linux. После этого обычные команды
`docker compose` из папки проекта автоматически подключают HTTPS-конфигурацию.
Порт 8080 доступен только на сервере; публичные 80/443 занимает Caddy.
Пустой `API_PUBLIC_URL` нужен, чтобы браузер обращался к API через HTTPS того же домена.

## Запуск

```bash
cd /opt/news/app
docker compose config --quiet
docker compose pull caddy
docker compose up -d --build backend frontend caddy
docker compose logs --tail=100 caddy
```

При пересоздании frontend возможен короткий перерыв. Первый выпуск сертификата
происходит уже на сервере после запуска Caddy; локально сертификат не выпускается.
При ошибке выпуска проверьте DNS, доступность портов и логи Caddy.
Не выполняйте `docker compose down -v`: это удаляет постоянные тома,
включая данные приложения и сертификаты.

## Проверка

```bash
curl -I http://news.sanext.ru/reports/19f8fb0da5d7.html
curl -I http://38.180.114.120/reports/19f8fb0da5d7.html
curl -I https://news.sanext.ru/reports/19f8fb0da5d7.html
docker compose ps
```

Первые две команды должны вернуть перенаправление на
`https://news.sanext.ru/reports/19f8fb0da5d7.html`, третья — `200`,
если отчёт ещё хранится на сервере. Не используйте `curl -k`: проверка должна
подтверждать доверие к сертификату.

Открывайте приложение через `https://news.sanext.ru`: ссылки на отчёты
формируются из адреса открытого приложения. Уже опубликованные HTML не нужно
генерировать заново. HTTPS-ссылки на сам IP не поддерживаются этой конфигурацией.

Сертификаты хранятся в томе `caddy_data`, продление выполняет работающий Caddy.
Документация: https://caddyserver.com/docs/automatic-https
