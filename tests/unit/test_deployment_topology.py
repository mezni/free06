from __future__ import annotations

from pathlib import Path

import yaml


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


class TestDockerComposeAndAdminNetworkRules:
    def test_compose_defines_separate_postgres_api_user_and_admin_services(self) -> None:
        compose_path = _repo_root() / "docker-compose.yml"
        data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
        services = data.get("services", {})

        for svc in ("postgres", "api", "user-ui", "admin-ui", "admin-gateway"):
            assert svc in services, f"Missing required service '{svc}' in docker-compose.yml"

        # admin-ui must not directly expose host ports; access goes through admin-gateway
        assert "ports" not in services["admin-ui"]
        assert "ports" in services["user-ui"]
        assert "ports" in services["admin-gateway"]

        # backend_net is internal so postgres is not exposed on external networks
        networks = data.get("networks", {})
        assert networks.get("backend_net", {}).get("internal") is True

    def test_admin_gateway_enforces_network_allowlist_sso_and_admin_role(self) -> None:
        nginx_path = _repo_root() / "deploy" / "admin-nginx.conf"
        conf = nginx_path.read_text(encoding="utf-8")

        assert "deny all;" in conf
        assert "X-OIDC-Subject" in conf or "x_oidc_subject" in conf
        assert "return 401" in conf
        assert "return 403" in conf
        assert "admin|platform_admin" in conf
