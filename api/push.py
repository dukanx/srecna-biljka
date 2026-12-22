"""
Web Push (VAPID) slanje notifikacija svim pretplaćenim browserima.

VAPID ključevi se čitaju iz .env (vidi gen_vapid.py za generisanje).
Pretplate se čuvaju u tabeli push_subscriptions.
"""
import os
import json

from pywebpush import webpush, WebPushException

VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY")
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY")
VAPID_CLAIM_EMAIL = os.getenv("VAPID_CLAIM_EMAIL", "mailto:admin@example.com")

# pywebpush traži da "sub" počinje sa mailto: ili https://. Bez toga svako
# slanje baca VapidException, pa nijedna notifikacija ne ode. Gola adresa iz
# .env se zato dopunjuje ovde, umesto da tiho obori push.
if VAPID_CLAIM_EMAIL and not VAPID_CLAIM_EMAIL.startswith(("mailto:", "https://")):
    VAPID_CLAIM_EMAIL = "mailto:" + VAPID_CLAIM_EMAIL

# Koliko sekundi push servis (Apple, Google, Mozilla) čuva poruku ako telefon
# trenutno nije dostupan: zaključan i u štednji, bez mreže, u avionskom režimu.
# pywebpush podrazumeva 0, a 0 znači "isporuči odmah ili baci". Zaključan
# iPhone tako gubi većinu notifikacija. Šest sati pokriva noć i duži prekid.
PUSH_TTL = int(os.getenv("PUSH_TTL", str(6 * 60 * 60)))

# Stanja zbog kojih treba nešto uraditi idu sa visokom hitnošću, da ih telefon
# u štednji baterije ne odloži. Ostala idu normalno.
URGENT_STATES = {"thirsty", "angry"}

# Bez ovoga zahtev ka push servisu može da visi neograničeno, a čeka ga upis
# očitavanja sa uređaja.
PUSH_TIMEOUT_S = 10


def is_configured():
    """True ako su VAPID ključevi postavljeni (inače push tiho preskačemo)."""
    return bool(VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY)


def get_subscriptions(conn):
    cur = conn.cursor()
    cur.execute("SELECT id, endpoint, p256dh, auth FROM push_subscriptions")
    rows = cur.fetchall()
    cur.close()
    return rows


def add_subscription(conn, endpoint, p256dh, auth):
    cur = conn.cursor()
    # ON CONFLICT: isti browser koji se ponovo pretplati ne pravi duplikat
    cur.execute(
        """
        INSERT INTO push_subscriptions (endpoint, p256dh, auth)
        VALUES (%s, %s, %s)
        ON CONFLICT (endpoint) DO UPDATE
            SET p256dh = EXCLUDED.p256dh, auth = EXCLUDED.auth
        """,
        (endpoint, p256dh, auth),
    )
    conn.commit()
    cur.close()


def remove_subscription(conn, endpoint):
    cur = conn.cursor()
    cur.execute("DELETE FROM push_subscriptions WHERE endpoint = %s", (endpoint,))
    conn.commit()
    cur.close()


def _delete_by_id(conn, sub_id):
    cur = conn.cursor()
    cur.execute("DELETE FROM push_subscriptions WHERE id = %s", (sub_id,))
    conn.commit()
    cur.close()


def send_to_all(conn, payload):
    """Pošalji `payload` (dict) kao push svim pretplatama.

    Vraća broj uspešno poslatih. Mrtve pretplate (410/404) automatski briše.
    """
    if not is_configured():
        return 0

    data = json.dumps(payload)
    urgency = "high" if payload.get("state") in URGENT_STATES else "normal"
    sent = 0

    for sub_id, endpoint, p256dh, auth in get_subscriptions(conn):
        subscription_info = {
            "endpoint": endpoint,
            "keys": {"p256dh": p256dh, "auth": auth},
        }
        try:
            webpush(
                subscription_info=subscription_info,
                data=data,
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims={"sub": VAPID_CLAIM_EMAIL},
                ttl=PUSH_TTL,
                headers={"Urgency": urgency},
                timeout=PUSH_TIMEOUT_S,
            )
            sent += 1
        except WebPushException as e:
            # 404/410 = pretplata više ne postoji (korisnik odjavio / deinstalirao)
            status = getattr(e.response, "status_code", None)
            if status in (404, 410):
                _delete_by_id(conn, sub_id)
            else:
                # Status i telo odgovora kažu zašto je servis odbio, npr. Apple
                # vraća 403 sa razlogom BadJwtToken kad mu se ne dopadne VAPID.
                body = getattr(e.response, "text", "")
                print(f"[push] {status} za {endpoint[:40]}...: {body[:200] or e}")
        except Exception as e:
            # Jedna loša pretplata ili mrežna greška ne sme da preskoči ostale.
            print(f"[push] Greška za {endpoint[:40]}...: {e!r}")

    return sent
