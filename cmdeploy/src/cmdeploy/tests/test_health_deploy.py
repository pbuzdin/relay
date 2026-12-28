from unittest.mock import MagicMock

from jinja2 import Environment, FileSystemLoader

from cmdeploy.basedeploy import activate_remote_units, get_resource
from cmdeploy.deployers import ChatmailVenvDeployer


def test_nginx_template_serves_velta_relay_health(make_config):
    config = make_config("chat.example.org")
    nginx_dir = get_resource("nginx")
    env = Environment(loader=FileSystemLoader(str(nginx_dir)))
    rendered = env.get_template("nginx.conf.j2").render(
        config=config,
        disable_ipv6=False,
        config_dir="/etc/nginx",
        stream_module="modules/ngx_stream_module.so",
        www_root="/var/www/html",
        cgi_dir="/usr/lib/cgi-bin",
    )
    assert "location = /.well-known/velta-relay-health {" in rendered
    assert "default_type application/json;" in rendered
    assert 'add_header Cache-Control "no-store";' in rendered


def test_chatmail_venv_deployer_includes_health_timer(make_config):
    config = make_config("chat.example.org")
    deployer = ChatmailVenvDeployer(config)
    assert "chatmail-health" in deployer.units
    assert "chatmail-health.timer" in deployer.units

    mock_deployer = MagicMock()
    activate_remote_units(mock_deployer, ("chatmail-health", "chatmail-health.timer"))
    mock_deployer.ensure_service.assert_any_call(
        "chatmail-health.service", running=False, enabled=False
    )
    mock_deployer.ensure_service.assert_any_call(
        "chatmail-health.timer", running=True, enabled=True
    )
