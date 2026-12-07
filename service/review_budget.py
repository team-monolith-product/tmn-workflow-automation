from service.db import connect

MONTHLY_NANODOLLARS = 100_000_000_000
SANDBOX_NANODOLLARS = 30_000_000
SANDBOX_SESSION_CENTS = 50
NANODOLLARS_PER_CENT = 10_000_000


class BudgetExhausted(RuntimeError):
    pass


class ReviewBudget:
    def reserve(self, inputs: int, outputs: int) -> int:
        return self._reserve(inputs * 1250 + outputs * 5000)

    def reserve_session(self) -> int:
        return self._reserve(
            SANDBOX_SESSION_CENTS * NANODOLLARS_PER_CENT + SANDBOX_NANODOLLARS
        )

    def settle_session(self, call: int, usage: dict | None) -> None:
        if usage is None:
            self._settle(call, SANDBOX_NANODOLLARS, 0, 0, 0, 0, True)
            return
        self.settle(call, usage, flex=True, sandbox_cost=SANDBOX_NANODOLLARS)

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

    def settle(
        self, call: int, usage: dict, flex: bool, *, sandbox_cost: int = 0
    ) -> None:
        details = usage["input_tokens_details"]
        cached = details["cached_tokens"]
        written = details.get("cache_write_tokens", usage["input_tokens"] - cached)
        ordinary = usage["input_tokens"] - cached - written
        outputs = usage["output_tokens"]
        if min(cached, written, ordinary, outputs) < 0:
            raise ValueError("Invalid Terra usage")
        billed = ordinary * 1000 + written * 1250 + cached * 50 + outputs * 5000
        if flex:
            billed = (billed + 1) // 2
        self._settle(
            call,
            billed + sandbox_cost,
            usage["input_tokens"],
            cached,
            written,
            outputs,
            flex,
        )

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
