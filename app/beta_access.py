"""Closed staging beta: authenticated waiting room, versioned policy, refund requests.

The access check applies to server routes, not just UI. No payment or refund is sent.
"""
import json
import logging
import os
from typing import Literal
from uuid import UUID
from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool
from app.config import settings
from app.admin import is_admin, restriction
from app.test_wallet import STAGING_ID, sandbox_open, enabled, access_expiry, key
from app.security import enforce_sliding_window

VOLUNTEER_TARGET = 10
POLICY_VERSION = "beta-2027-01-01-v1"
POLICY = {
    "version": POLICY_VERSION,
    "terms": [
        "Закрытая бета AURA VIBE предназначена для участников от 18 лет. Участие бесплатно, доступ выдаёт администратор на ограниченный срок.",
        "T★ — виртуальные тестовые единицы без денежной ценности. Их нельзя купить за деньги, вывести, перевести или обменять. Реальные продажи, платежи и выплаты отключены.",
        "Используйте только свои материалы или материалы, на которые у вас есть права. Не публикуйте чужие персональные данные, незаконный контент, угрозы, травлю, мошеннические предложения или спам. Не накручивайте активность и не обходите ограничения.",
        "Публикация в ленте или маркете делает выбранную работу видимой участникам; отправка и публикация набора в Telegram выполняются по вашей инициативе. Возможности и квоты могут ограничиваться. Сохраняйте важные работы на устройство.",
        "При нарушениях доступ может быть ограничен. Вы можете обратиться в поддержку для разъяснения, обжалования или прекращения участия. Права, предусмотренные применимым законодательством, сохраняются."
    ],
    "privacy": [
        "Оператор тестового сервиса — владелец проекта AURA VIBE и тестового бота @AuraIA261bot. Контакт: раздел «Поддержка» в приложении. Для коммерческого запуска потребуется указать юридические сведения оператора.",
        "При входе Telegram передаёт данные авторизации, включая Telegram ID и имя пользователя. Сервер проверяет подпись, хранит ID, username, статус доступа, подтверждение правил и данные активности. Для безопасности применяются ограничители запросов и журналы событий.",
        "Сервис хранит сохранённые работы, тексты запросов, настройки, публикации, сообщения поддержки и тестовые операции. Данные нужны для работы функций, защиты, модерации и проверки беты. Черновики могут сохраняться на устройстве. Не загружайте чувствительные сведения.",
        "Инфраструктура теста: Railway, PostgreSQL, Redis. При использовании AI запросы и выбранные изображения передаются Cloudflare; Telegram обрабатывает вход, отправку и установку стикеров. Эти сервисы могут обрабатывать данные за пределами вашей страны. Не используйте AI для конфиденциальных данных.",
        "Доступ к закрытым данным ограничен серверными правами. Срок сессии ограничен; по окончании допуска данные не удаляются автоматически. Сведения хранятся для тестирования, поддержки и безопасности. Через поддержку можно запросить доступ, исправление или удаление данных; запрос рассматривается с учётом необходимых обязательств и технических ограничений.",
        "Не отправляйте пароли, коды, данные карт, seed-фразы и чужие персональные данные. Для прекращения участия или запроса по приватности используйте поддержку."
    ],
    "refunds": [
        "Бета бесплатна. T★ не являются деньгами или Telegram Stars. Запрос на проверку тестовой операции не создаёт реального возврата или автоматического изменения баланса.",
        "Если тестовая покупка прошла неверно, выберите её в журнале тестового кошелька и опишите проблему. Заявка поступит администратору, а ответ появится в истории поддержки.",
        "Если вам необходимо разобраться с прежней реальной операцией, укажите номер принадлежащего вам заказа. Не оплачивайте повторно до проверки. Администратор сверяет заказ, подтверждение Telegram и журнал возвратов; решение зависит от обстоятельств и применимых правил. Реальные возвраты здесь не инициируются.",
        "После отдельного разрешения коммерческие цифровые покупки будут проводиться через Telegram Stars. Возврат, если применим, осуществляется через Telegram; не в криптовалюте и не на стороннюю карту."
    ]
}

def required():
    return os.getenv("RAILWAY_ENVIRONMENT_ID") == STAGING_ID and settings.closed_beta_enabled

async def status(conn, cache, uid):
    active = required()
    admin = is_admin(uid)
    expiry = await access_expiry(cache,uid) if active else 0
    # Existing owner-designated legacy QA accounts retain their designation.
    invited = bool(admin or (active and sandbox_open() and (enabled(uid) or
                    (settings.beta_ai_tester_id > 0 and uid == settings.beta_ai_tester_id) or expiry)))
    accepted = bool(await conn.fetchval("SELECT 1 FROM beta_policy_acceptances WHERE user_id=$1 AND version=$2",uid,POLICY_VERSION)) if active else False
    eligible = not active or (sandbox_open() and invited and (admin or accepted))
    return {"required":active,"invited":invited,"accepted":accepted,"eligible":eligible,
            "expires_at":expiry,"version":POLICY_VERSION,"available":not active or sandbox_open(),"admin":admin}

EXEMPT = {("GET","/api/beta/status"),("POST","/api/beta/accept"),("POST","/api/beta/apply"),("POST","/api/preferences/language"),("GET","/api/support/history"),
          ("POST","/api/support/ask"),("POST","/api/privacy/request"),("POST","/api/beta/refund-request")}
async def enforce(conn,cache,uid,method,path):
    if not required() or (method,path) in EXEMPT:
        return
    s=await status(conn,cache,uid)
    if not s["available"]:
        raise HTTPException(503,"Closed beta temporarily unavailable")
    if not s["invited"]:
        raise HTTPException(403,"Closed beta invitation required")
    if not s["eligible"]:
        raise HTTPException(403,"Beta policy acceptance required")

class Acceptance(BaseModel):
    version: str=Field(max_length=64)
    terms: StrictBool
    privacy_acknowledged: StrictBool
    adult: StrictBool

class VolunteerApplication(BaseModel):
    version: str = Field(max_length=64)
    platform: Literal["ios","android","other"]
    adult: StrictBool
    privacy_acknowledged: StrictBool

class RefundRequest(BaseModel):
    kind: Literal["test","stars"]
    reference_id: UUID
    reason: str=Field(min_length=5,max_length=400)

# Fixed server-owned catalog. Results are a tester's self-report, not automated evidence.
CHECKLIST_VERSION = "beta-checklist-v1"
CHECKLIST = (
    ("access","1. Вход и интерфейс","Вход и приглашение","Откройте тестового бота, проверьте вход, условия и доступ."),
    ("tabs","1. Вход и интерфейс","Навигация","Откройте все 5 разделов; проверьте кнопки, возврат, закрытие окон."),
    ("layout","1. Вход и интерфейс","Экран и клавиатура","Проверьте прокрутку, мелкие экраны, светлую и тёмную темы, ввод текста."),
    ("template","2. Студия","Шаблоны","Выберите шаблон, измените надпись, цвет и стиль, сохраните PNG."),
    ("drawing","2. Студия","Редактор","Нарисуйте изображение, проверьте инструменты и сохранение работы."),
    ("ai_text","2. Студия","AI по тексту","При наличии квоты попробуйте одну генерацию, оцените результат. Не повторяйте запросы при исчерпании квоты."),
    ("ai_photo","2. Студия","AI по фото","При наличии квоты обработайте собственное неконфиденциальное фото. Подтвердите передачу провайдеру."),
    ("gallery","3. Работы и Telegram","Галерея и экспорт","Найдите сохранённую работу, откройте предпросмотр и доступный формат экспорта."),
    ("sticker","3. Работы и Telegram","Отправка стикера","Отправьте собственный стикер в Telegram; проверьте вид и прозрачность."),
    ("pack","3. Работы и Telegram","Стикерпак","По возможности соберите набор, установите его и отправьте стикер в чат."),
    ("market","4. Маркет и авторы","Каталог и поиск","Откройте карточки, фильтры, поиск и список избранного."),
    ("creator","4. Маркет и авторы","Кабинет автора","Подготовьте свою работу к публикации, проверьте статус модерации."),
    ("orders","4. Маркет и авторы","Творческая заявка","Если функция доступна, создайте тестовую заявку без оплаты."),
    ("feed","5. Сообщество","Лента и реакции","Просмотрите ленту, отметьте понравившуюся работу, отмените отметку, проверьте доступные комментарии."),
    ("community","5. Сообщество","Конкурсы и гильдии","Откройте задания, конкурсы и гильдии. Участвуйте только от своего аккаунта без накруток."),
    ("invite","5. Сообщество","Приглашения","Проверьте ссылку приглашения без массовых рассылок."),
    ("wallet","6. Кошелёк и возвраты","Тестовый баланс","Проверьте баланс T★. Совершите одну тестовую покупку и сравните остаток с ценой. Реальные платежи не нужны."),
    ("history","6. Кошелёк и возвраты","История операций","Проверьте наличие тестовой операции и понятность описания."),
    ("refund","6. Кошелёк и возвраты","Заявка на возврат","Подайте заявку на проверку своей тестовой операции. Повторный запрос не должен создавать дубликат или менять баланс."),
    ("reopen","7. Стабильность и отзыв","Повторный вход","Закройте приложение, откройте снова, проверьте сохранённые работы и свой прогресс."),
    ("network","7. Стабильность и отзыв","Интернет и ошибки","Переключитесь между Wi-Fi и мобильной сетью; проверьте понятность сообщений. Не создавайте нагрузку."),
    ("privacy","7. Стабильность и отзыв","Приватность и помощь","Убедитесь, что видите только свои приватные данные. Откройте правила и поддержку, не проверяйте чужие аккаунты."),
    ("feedback","7. Стабильность и отзыв","Итоговый отзыв","Отправьте через поддержку оценку дизайна, удобства, скорости, AI и интереса к маркету; назовите 3 плюса и 3 улучшения."),
)
CHECKLIST_IDS = frozenset(x[0] for x in CHECKLIST)

class ChecklistResult(BaseModel):
    version: str = Field(max_length=64)
    task_id: str = Field(max_length=32)
    result: Literal["todo","passed","issue","blocked"]

async def checklist_snapshot(conn,uid):
    rows=await conn.fetch("SELECT task_id,result FROM beta_checklist_results WHERE user_id=$1 AND version=$2",uid,CHECKLIST_VERSION)
    states={r["task_id"]:r["result"] for r in rows}
    items=[{"id":i,"group":g,"title":t,"instruction":d,"result":states.get(i,"todo")} for i,g,t,d in CHECKLIST]
    counts={k:sum(x["result"]==k for x in items) for k in ("todo","passed","issue","blocked")}
    return {"version":CHECKLIST_VERSION,"items":items,"counts":counts,"total":len(items),
            "checked":counts["passed"]+counts["issue"],"self_reported":True}

def install(app,get_user,get_db,get_cache,lock_user):
    async def checklist_gate(conn,uid):
        if not required() or not sandbox_open():
            raise HTTPException(404,"Beta testing is unavailable")
        if not (await status(conn,get_cache(),uid))["eligible"]:
            raise HTTPException(403,"Closed beta invitation required")
        if await restriction(conn,uid) or await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",uid) is not False:
            raise HTTPException(403,"Account restricted")

    @app.get("/api/beta/checklist")
    async def get_checklist(uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            await checklist_gate(conn,uid)
            return await checklist_snapshot(conn,uid)

    @app.post("/api/beta/checklist")
    async def save_checklist(body:ChecklistResult,uid=Depends(get_user)):
        await enforce_sliding_window(get_cache(),uid,40,60,"beta-checklist")
        if body.version!=CHECKLIST_VERSION or body.task_id not in CHECKLIST_IDS:
            raise HTTPException(422,"Invalid beta checklist task")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            await checklist_gate(conn,uid)
            if body.result=="todo":
                await conn.execute("DELETE FROM beta_checklist_results WHERE user_id=$1 AND version=$2 AND task_id=$3",uid,CHECKLIST_VERSION,body.task_id)
            else:
                await conn.execute("""INSERT INTO beta_checklist_results(user_id,version,task_id,result) VALUES($1,$2,$3,$4)
                    ON CONFLICT(user_id,version,task_id) DO UPDATE SET result=excluded.result,updated_at=now()
                    WHERE beta_checklist_results.result<>excluded.result""",uid,CHECKLIST_VERSION,body.task_id,body.result)
            return await checklist_snapshot(conn,uid)

    @app.get("/api/admin/beta/checklist/{target}")
    async def admin_checklist(target:int,uid=Depends(get_user)):
        if not is_admin(uid):
            raise HTTPException(403,"Administrator access required")
        if not 0<target<2**52:
            raise HTTPException(404,"User not found")
        async with get_db().acquire() as conn:
            await checklist_gate(conn,uid)
            if not await conn.fetchval("SELECT 1 FROM users WHERE telegram_id=$1",target):
                raise HTTPException(404,"User not found")
            return await checklist_snapshot(conn,target)

    @app.get("/api/beta/policy")
    async def policy():
        return POLICY

    @app.get("/api/beta/status")
    async def beta_status(uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            result=await status(conn,get_cache(),uid)
            result["applied"]=bool(await conn.fetchval("SELECT 1 FROM beta_volunteer_applications WHERE user_id=$1",uid)) if required() else False
            result["recruitment_full"]=bool(await conn.fetchval("SELECT count(*) FROM beta_volunteer_applications")>=VOLUNTEER_TARGET) if required() else False
            result["language"]=await conn.fetchval("SELECT language_pref FROM users WHERE telegram_id=$1",uid)
            return result

    @app.post("/api/beta/apply")
    async def apply_volunteer(body:VolunteerApplication,uid=Depends(get_user)):
        if not required() or not sandbox_open():
            raise HTTPException(404,"Beta testing is unavailable")
        if body.version!=POLICY_VERSION or not (body.adult and body.privacy_acknowledged):
            raise HTTPException(422,"Confirm current beta policy")
        await enforce_sliding_window(get_cache(),uid,5,60,"beta-apply")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            if await restriction(conn,uid) or await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",uid) is not False:
                raise HTTPException(403,"Account restricted")
            if (await status(conn,get_cache(),uid))["invited"]:
                raise HTTPException(409,"Beta access already assigned")
            if await conn.fetchval("SELECT 1 FROM beta_volunteer_applications WHERE user_id=$1",uid):
                return {"applied":True,"created":False}
            await enforce_sliding_window(get_cache(),0,10,3600,"beta-apply-global")
            await conn.execute("SELECT pg_advisory_xact_lock(61428,2)")
            count=await conn.fetchval("SELECT count(*) FROM beta_volunteer_applications")
            if count>=VOLUNTEER_TARGET:
                raise HTTPException(429,"Набор завершён")
            created=await conn.fetchval("""INSERT INTO beta_volunteer_applications(user_id,platform,policy_version)
                VALUES($1,$2,$3) ON CONFLICT DO NOTHING RETURNING 1""",uid,body.platform,body.version)
        if created:
            logging.getLogger("aura").warning("AURA_BETA_VOLUNTEER_APPLICATION platform=%s",body.platform)
            if count+1==VOLUNTEER_TARGET:
                logging.getLogger("aura").warning("AURA_BETA_RECRUITMENT_FULL total=%s",VOLUNTEER_TARGET)
        return {"applied":True,"created":bool(created)}

    @app.get("/api/admin/beta/applications")
    async def volunteer_queue(uid=Depends(get_user)):
        if not is_admin(uid):
            raise HTTPException(403,"Administrator access required")
        async with get_db().acquire() as conn:
            await checklist_gate(conn,uid)
            rows=await conn.fetch("""SELECT a.user_id AS telegram_id,u.username,a.platform,a.created_at
                FROM beta_volunteer_applications a JOIN users u ON u.telegram_id=a.user_id
                ORDER BY a.created_at DESC LIMIT 50""")
        items=[]
        for row in rows:
            item=dict(row)
            item["active"]=bool(await access_expiry(get_cache(),row["telegram_id"]))
            items.append(item)
        return {"items":items,"limit":VOLUNTEER_TARGET,"recruitment_full":len(items)>=VOLUNTEER_TARGET}

    @app.post("/api/beta/accept")
    async def accept(body:Acceptance,uid=Depends(get_user)):
        if not required() or not sandbox_open():
            raise HTTPException(404,"Beta testing is unavailable")
        if body.version!=POLICY_VERSION or not (body.terms and body.privacy_acknowledged and body.adult):
            raise HTTPException(422,"Confirm current beta policy")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            s=await status(conn,get_cache(),uid)
            if not s["invited"]:
                raise HTTPException(403,"Closed beta invitation required")
            if await restriction(conn,uid) or await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",uid) is not False:
                raise HTTPException(403,"Account restricted")
            await conn.execute("INSERT INTO beta_policy_acceptances(user_id,version) VALUES($1,$2) ON CONFLICT DO NOTHING",uid,POLICY_VERSION)
            return await status(conn,get_cache(),uid)

    @app.post("/api/beta/refund-request")
    async def request_refund(body:RefundRequest,uid=Depends(get_user)):
        if not required():
            raise HTTPException(404,"Beta testing is unavailable")
        await enforce_sliding_window(get_cache(),uid,5,60,"beta-refund")
        reason=body.reason.strip()
        if len(reason)<5:
            raise HTTPException(422,"Describe refund problem")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            previous=await conn.fetchrow("""SELECT r.ticket_id,t.status FROM beta_refund_requests r
                 JOIN support_tickets t USING(ticket_id) WHERE r.user_id=$1 AND r.kind=$2 AND r.reference_id=$3""",uid,body.kind,body.reference_id)
            if previous:
                return dict(previous)|{"money_moved":False}
            if body.kind=="test":
                raw=await get_cache().get(key(uid))
                receipt=next((r for r in json.loads(raw)["receipts"] if r["request_id"]==str(body.reference_id) and r["amount"]>0),None) if raw else None
                if not receipt:
                    raise HTTPException(404,"Purchase not found")
                label="Тестовая операция T★"
            else:
                if not await conn.fetchval("SELECT 1 FROM orders WHERE order_id=$1 AND user_id=$2",body.reference_id,uid):
                    raise HTTPException(404,"Order not found")
                label="Заказ Telegram Stars (проверка, не возврат)"
            await conn.execute("SELECT pg_advisory_xact_lock(61428,1)")
            if await conn.fetchval("SELECT count(*) FROM support_tickets")>=5000:
                raise HTTPException(503,"Beta support capacity reached")
            if await conn.fetchval("SELECT count(*) FROM beta_refund_requests WHERE user_id=$1 AND created_at>now()-interval '24 hours'",uid)>=3:
                raise HTTPException(429,"Report limit reached")
            ticket=await conn.fetchval("""INSERT INTO support_tickets(user_id,question,ai_answer,escalated,status)
                VALUES($1,$2,$3,true,'escalated') RETURNING ticket_id""",uid,
                label+" · "+str(body.reference_id)+"\n"+reason,
                "Заявка передана администратору. Средства и тестовый баланс не изменены. Ответ появится в истории поддержки.")
            await conn.execute("INSERT INTO beta_refund_requests(user_id,kind,reference_id,ticket_id) VALUES($1,$2,$3,$4)",uid,body.kind,body.reference_id,ticket)
            return {"ticket_id":ticket,"status":"escalated","money_moved":False}
