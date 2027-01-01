"""Closed staging beta: authenticated waiting room, versioned policy, refund requests.

The access check applies to server routes, not just UI. No payment or refund is sent.
"""
import json
import os
from typing import Literal
from uuid import UUID
from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool
from app.config import settings
from app.admin import is_admin, restriction
from app.test_wallet import STAGING_ID, sandbox_open, enabled, access_expiry, key
from app.security import enforce_sliding_window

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

EXEMPT = {("GET","/api/beta/status"),("POST","/api/beta/accept"),("GET","/api/support/history"),
          ("POST","/api/support/ask"),("POST","/api/beta/refund-request")}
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

class RefundRequest(BaseModel):
    kind: Literal["test","stars"]
    reference_id: UUID
    reason: str=Field(min_length=5,max_length=400)

def install(app,get_user,get_db,get_cache,lock_user):
    @app.get("/api/beta/policy")
    async def policy():
        return POLICY

    @app.get("/api/beta/status")
    async def beta_status(uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            return await status(conn,get_cache(),uid)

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
