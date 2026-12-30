import asyncio
import asyncpg
from app.config import settings
async def release_matured_referral_holds():
    conn=await asyncpg.connect(settings.database_url)
    try:
        rows=await conn.fetch("""UPDATE referral_ledger r SET status='available'
            FROM orders o,users u WHERE r.source_order_id=o.order_id AND r.beneficiary_id=u.telegram_id
            AND r.status='hold' AND r.available_at<=now() AND o.status='paid' AND NOT u.is_frozen RETURNING r.id""")
        return len(rows)
    finally:
        await conn.close()
if __name__=="__main__":
    print("Released matured referral holds:",asyncio.run(release_matured_referral_holds()))
