# X касса

Локальный платёжный оператор для стенда Нейрослопа. Хранит платежи и очередь уведомлений в собственном SQLite. После завершения оплаты открывает квитанцию на стороне оператора. Ссылка «Вернуться в Нейрослоп» ведёт на сохранённый адрес магазина.

| Тестовая карта | Срок | CVC | Исход |
|---|---|---|---|
| 0000 0000 0000 0001 | 12/39 | 000 | Оплачивает любую допустимую сумму |
| 0000 0000 0000 0002 | 12/39 | 000 | Отказ с причиной insufficient_funds |

Обе карты вымышлены. Форма заполняется кнопками выбора или вручную. В платёжном объекте остаётся только маска карты.

## Контракт

- Три метода v3 покрывают одностадийную оплату с переходом на форму и сверку. Это POST /v3/payments, GET /v3/payments/{id} и GET /v3/payments. Заголовок Idempotence-Key обязателен для POST. Ответ на создание сохраняется на 24 часа, тогда как GET возвращает текущий статус.
- Список упорядочен от новых к старым, с ID как дополнительным ключом порядка. Курсор передаётся при прежних фильтрах. Поддерживаются статус, способ оплаты и границы created_at и captured_at.
- Валидные конечные состояния локальной одностадийной оплаты — succeeded и canceled. Эмулятор возвращает ошибку для повторного использования ключа с изменённым телом. Это выбранное поведение локальной среды.
- Отдельное состояние доставки позволяет сохранить платёж при перезапуске магазина, временном разрыве связи или потере уведомления. Успешное подтверждение — HTTP 200. Локальные интервалы между автоматическими повторами — 1, 2, 5, 10, 30 и затем 60 секунд до границы 24 часов от события. Ручной повтор запускается явно из панели.

Для проверки обязательных форматов использовалась документация внешнего провайдера. [Формат обмена](https://yookassa.ru/developers/using-api/interaction-format) · [Списки](https://yookassa.ru/developers/using-api/lists) · [Уведомления](https://yookassa.ru/developers/using-api/webhooks)

### Создание и повтор запроса

Пример работает с локальной X кассой на порту 8001. Для Basic Auth возьмите локальные `XKASSA_SHOP_ID` и `XKASSA_SECRET` из конфигурации сервиса. Каждый запуск создаёт независимый платёж на 1 000 ₽ с уникальной меткой. Для оплаты откройте ссылку из последней строки и выберите карту на форме.

~~~powershell
$base = 'http://localhost:8001/v3/payments'
$credentials = [Text.Encoding]::UTF8.GetBytes("${env:XKASSA_SHOP_ID}:${env:XKASSA_SECRET}")
$auth = @{ Authorization = 'Basic ' + [Convert]::ToBase64String($credentials) }
$requestId = [Guid]::NewGuid().ToString()
$headers = $auth + @{ 'Idempotence-Key' = $requestId }
$body = @{
    amount = @{ value = '1000.00'; currency = 'RUB' }
    capture = $true
    confirmation = @{ type = 'redirect'; return_url = 'http://localhost:8000/' }
    description = 'Локальная проверка контракта'
    metadata = @{ topup_id = $requestId }
} | ConvertTo-Json -Depth 4 -Compress

$request = @{ Uri = $base; Method = 'Post'; Headers = $headers
              ContentType = 'application/json; charset=utf-8'
              Body = [Text.Encoding]::UTF8.GetBytes($body) }
$first = Invoke-RestMethod @request
$repeat = Invoke-RestMethod @request
if ($first.id -ne $repeat.id) { throw 'Повтор вернул другой платёж' }
$first.confirmation.confirmation_url
~~~

Оба POST возвращают HTTP 200 и исходный объект `pending` с тем же `id`. Повтор в течение 24 часов с тем же ключом и изменённой суммой возвращает HTTP 400, `code: invalid_request` и `parameter: Idempotence-Key`. После оплаты или отмены актуальный результат проверяйте чтением по ID. Платёж из примера создан напрямую через X кассу. Заявка с этой меткой в кабинете отсутствует, поэтому зачисления в Нейрослопе не будет.

~~~powershell
$payment = Invoke-RestMethod -Uri "$base/$($first.id)" -Headers $auth
$payment | Select-Object id, status, paid, cancellation_details
$query = 'status=succeeded&limit=1'
$page = Invoke-RestMethod -Uri "${base}?${query}" -Headers $auth
if ($page.next_cursor) {
    $cursor = [Uri]::EscapeDataString($page.next_cursor)
    $next = Invoke-RestMethod -Uri "${base}?${query}&cursor=${cursor}" -Headers $auth
}
~~~

При успешной оплате `status` становится `succeeded` и `paid` становится `true`. Для карты без баланса `status` становится `canceled`, а `cancellation_details.reason` равен `insufficient_funds`. Список возвращает объект `type: list` с массивом `items`. Поле `next_cursor` появляется, когда дальше есть платежи с теми же фильтрами.

## Управление сценарием

Панель по адресу [http://localhost:8001/demo](http://localhost:8001/demo) позволяет выбрать режим новых уведомлений, удержать событие, доставить его, потерять или повторить дважды. В строке платежа видны попытки доставки и ответы магазина.

| Маршрут стенда | Вход или результат |
|---|---|
| POST /__demo/hooks/mode | JSON с полем mode. Значения normal, hold, drop |
| GET /__demo/hooks/{payment_id} | Состояние, дата события, следующая попытка, attempts и batch_pending |
| POST /__demo/hooks/{payment_id}/{action} | hold, drop, release или repeat. Для повтора можно указать count от 1 до 20 |
| POST /__demo/faults | create_delay_seconds задерживает HTTP-ответ после записи. Ошибки задаются отдельно для создания, списка и чтения по ID. null снимает ошибку |

Параметр XKASSA_DEMO_CONTROLS=0 закрывает панель и служебные маршруты. Основные вызовы магазина идут через v3 и вебхук.

## Проверки компонента

~~~powershell
python -m unittest xkassa.tests.test_operator -v
~~~

Фикстуры проверяют обе карты, ошибки HTTP, пагинацию, гонку создания, исходный ответ после перезапуска, выдачу платежа до ответа POST, удержание, длительность повторов и смену отказа на подтверждение.
