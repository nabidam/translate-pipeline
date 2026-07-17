"""Multi-account support for the translate pipeline (pure logic, no OpenAI I/O).

resolve_key_envs picks the ordered list of env-var names holding api keys.
AccountPool tracks which accounts are rate-limited for the current UTC day.
Accounts holds the env->client map plus the pool, and selects the client that
owns a given batch.
"""

import os
import httpx
from openai import OpenAI
import logging

logger = logging.getLogger("translate_accounts")


def resolve_key_envs(llm_cfg):
    envs = llm_cfg.get("api_key_envs")
    if envs:
        return list(envs)
    return [llm_cfg["api_key_env"]]


class AccountPool:
    def __init__(self, envs):
        self.envs = list(envs)
        self.exhausted = {}  # env -> datetime.date it was exhausted

    def available(self, today):
        return [env for env in self.envs if self.exhausted.get(env) != today]

    def mark_exhausted(self, env, today):
        self.exhausted[env] = today

    def all_exhausted(self, today):
        return not self.available(today)


class Accounts:
    def __init__(self, clients, pool):
        self.clients = clients  # {env: OpenAI client}
        self.pool = pool

    @classmethod
    def single(cls, client, env="acct0"):
        return cls({env: client}, AccountPool([env]))

    def client_for(self, env):
        if env in self.clients:
            return self.clients[env]
        return next(iter(self.clients.values()))

    def first_env(self):
        return next(iter(self.clients))


def _make_client_for_env(llm_cfg, env):
    api_key = os.environ.get(env, "EMPTY")
    timeout_val = llm_cfg.get("timeout", 120)

    kwargs = {
        "base_url": llm_cfg["base_url"],
        "api_key": api_key,
        "timeout": timeout_val,
        "max_retries": llm_cfg.get("max_retries", 2),
    }
    # Optional outbound proxy. `proxy` may be a literal URL or the name of an
    # env var holding one (proxy_env); the literal `proxy` wins if both are set.
    proxy = llm_cfg.get("proxy")
    if not proxy and llm_cfg.get("proxy_env"):
        proxy = os.environ.get(llm_cfg["proxy_env"])

    if proxy:
        logger.info(f"OpenAI client ({env}) would connect through proxy: {proxy}")
        kwargs["http_client"] = httpx.Client(proxy=proxy, timeout=timeout_val)
    else:
        logger.info(f"OpenAI client ({env}) would connect direct. (without proxy)")

    return OpenAI(**kwargs)


def build_accounts(llm_cfg):
    envs = resolve_key_envs(llm_cfg)
    clients = {env: _make_client_for_env(llm_cfg, env) for env in envs}
    return Accounts(clients, AccountPool(envs))
