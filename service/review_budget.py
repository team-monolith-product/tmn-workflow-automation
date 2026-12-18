from service.db import connect

MONTHLY_NANODOLLARS = 100_000_000_000
SANDBOX_NANODOLLARS = 30_000_000
SANDBOX_SESSION_CENTS = 50
NANODOLLARS_PER_CENT = 10_000_000


class BudgetExhausted(RuntimeError):
    pass


class ReviewBudget:
    def __init__(self, *, sandbox: bool = True) -> None:
        self.sandbox_cost = SANDBOX_NANODOLLARS if sandbox else 0

    def reserve_session(self) -> int:
        return self._reserve(
            SANDBOX_SESSION_CENTS * NANODOLLARS_PER_CENT + self.sandbox_cost
        )

    def settle_session(self, call: int, usage: dict | None) -> None:
        if usage is None:
            self._settle(call, self.sandbox_cost, 0, 0, 0, 0, True)
            return

        details = usage["input_tokens_details"]
        cached = details["cached_tokens"]
        written = details.get("cache_write_tokens", usage["input_tokens"] - cached)
        ordinary = usage["input_tokens"] - cached - written
        outputs = usage["output_tokens"]
        if min(cached, written, ordinary, outputs) < 0:
            raise ValueError("Invalid Terra usage")
        billed = ordinary * 1000 + written * 1250 + cached * 50 + outputs * 5000
        self._settle(
            call,
            (billed + 1) // 2 + self.sandbox_cost,
            usage["input_tokens"],
            cached,
            written,
            outputs,
            True,
        )

    def release_session(self, call: int) -> None:
        self._settle(call, 0, 0, 0, 0, 0, True)

    def _reserve(self, ceiling: int) -> int:
        with connect() as db:
            period = db.execute(
                "SELECT date_trunc('month', now() AT TIME ZONE INTERVAL '+09:00')::date AS month"
            ).fetchone()["month"]
            db.execute(
                "INSERT INTO pr_security_spend VALUES (%s, 0) ON CONFLICT DO NOTHING",
                (period,),
            )
            row = db.execute(
                "UPDATE pr_security_spend SET nanodollars = nanodollars + %s "
                "WHERE period = %s AND nanodollars + %s <= %s RETURNING period",
                (ceiling, period, ceiling, MONTHLY_NANODOLLARS),
            ).fetchone()
            if not row:
                raise BudgetExhausted("이번 달 Terra 보안 리뷰 예산에 도달했습니다.")
            return db.execute(
                "INSERT INTO pr_security_call(period,reserved) VALUES (%s,%s) RETURNING id",
                (period, ceiling),
            ).fetchone()["id"]

    def _settle(
        self,
        call: int,
        billed: int,
        inputs: int,
        cached: int,
        written: int,
        outputs: int,
        flex: bool,
    ) -> None:
        with connect() as db:
            row = db.execute(
                "UPDATE pr_security_call SET billed=%s,input_tokens=%s,cached_tokens=%s,cache_write_tokens=%s,output_tokens=%s,flex=%s "
                "WHERE id=%s AND billed IS NULL "
                "RETURNING period,reserved",
                (billed, inputs, cached, written, outputs, flex, call),
            ).fetchone()
            if row:
                db.execute(
                    "UPDATE pr_security_spend SET nanodollars=nanodollars+%s WHERE period=%s",
                    (billed - row["reserved"], row["period"]),
                )
