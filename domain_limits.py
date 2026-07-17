"""Soft admission limits based on cleaned dataset counts per main domain."""

import logging

from models import DatasetMetric


logger = logging.getLogger("domain_limits")


class DomainLimitPolicy:
    """Reads configured clean-count limits and reports domains currently capped."""

    def __init__(self, db, translate_cfg: dict):
        self.db = db
        raw_limits = translate_cfg.get("domain_clean_limits", {})
        if raw_limits is None:
            raw_limits = {}
        if not isinstance(raw_limits, dict):
            raise ValueError("translate.domain_clean_limits must be a mapping")

        self.limits = {}
        for domain, limit in raw_limits.items():
            if not isinstance(domain, str) or not domain.strip():
                raise ValueError("domain limit names must be non-empty strings")
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                raise ValueError(
                    f"domain limit for {domain!r} must be a non-negative integer"
                )
            self.limits[domain] = limit
        self._last_blocked = None

    def blocked_domains(self) -> set[str]:
        """Return limited domains with clean count at or above their soft cap."""
        return {
            status["domain"]
            for status in self.statuses()
            if status["blocked"]
        }

    def statuses(self) -> list[dict]:
        """Return clean-count and remaining-capacity status for each limit."""
        if not self.limits:
            return []
        with self.db.get_session() as session:
            counts = dict(
                session.query(DatasetMetric.domain, DatasetMetric.count)
                .filter(
                    DatasetMetric.dataset == "clean",
                    DatasetMetric.domain.in_(self.limits),
                )
                .all()
            )
        statuses = [
            {
                "domain": domain,
                "clean": counts.get(domain, 0),
                "limit": limit,
                "remaining": max(limit - counts.get(domain, 0), 0),
                "blocked": counts.get(domain, 0) >= limit,
            }
            for domain, limit in sorted(self.limits.items())
        ]
        blocked = {status["domain"] for status in statuses if status["blocked"]}
        if blocked != self._last_blocked:
            logger.info(
                "Domain clean limits | blocked=%s | configured=%s",
                sorted(blocked),
                self.limits,
            )
            self._last_blocked = blocked
        return statuses

    def log_summary(self):
        """Log configured capacities once at the start of a daemon tick."""
        statuses = self.statuses()
        if not statuses:
            return
        summary = "; ".join(
            "%(domain)s clean=%(clean)d/%(limit)d remaining=%(remaining)d %(state)s"
            % {**status, "state": "CAPPED" if status["blocked"] else "open"}
            for status in statuses
        )
        logger.info("DOMAIN LIMITS | %s", summary)
