# SPDX-License-Identifier: AGPL-3.0-only
"""Offline structure checks for the optional ECS Dial-a-Sermon streamer template."""

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "deploy" / "aws" / "dial-a-sermon-ecs.yaml"


class _CfnLoader(yaml.SafeLoader):
    pass


def _tag(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> dict[str, Any]:
    name = "Ref" if suffix == "Ref" else f"Fn::{suffix}"
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        assert isinstance(node, yaml.MappingNode)
        value = loader.construct_mapping(node, deep=True)
    return {name: value}


_CfnLoader.add_multi_constructor("!", _tag)


def template() -> dict[str, Any]:
    loaded = yaml.load(TEMPLATE.read_text(), Loader=_CfnLoader)
    assert isinstance(loaded, dict)
    return loaded


def test_ecs_streamer_template_fargate_shape_and_health_checks() -> None:
    doc = template()
    resources = doc["Resources"]
    task = resources["TaskDefinition"]["Properties"]
    assert task["RequiresCompatibilities"] == ["FARGATE"]
    assert task["Cpu"] == "256"
    assert task["Memory"] == "512"
    container = task["ContainerDefinitions"][0]
    assert container["Command"] == ["python", "-m", "georg.dial_a_sermon.stream_server"]
    assert container["PortMappings"][0]["ContainerPort"] == 8080
    assert "/healthz" in container["HealthCheck"]["Command"][1]
    assert container["LogConfiguration"]["LogDriver"] == "awslogs"

    target = resources["TargetGroup"]["Properties"]
    assert target["TargetType"] == "ip"
    assert target["HealthCheckPath"] == "/healthz"
    load_balancer = resources["LoadBalancer"]["Properties"]
    assert {
        "Key": "idle_timeout.timeout_seconds",
        "Value": "3600",
    } in load_balancer["LoadBalancerAttributes"]
    service_resource = resources["Service"]
    assert service_resource["DependsOn"] == "HttpListener"
    service = service_resource["Properties"]
    assert service["LaunchType"] == "FARGATE"
    assert service["NetworkConfiguration"]["AwsvpcConfiguration"]["SecurityGroups"] == [
        {"Ref": "ServiceSecurityGroup"}
    ]


def test_ecs_streamer_template_secret_and_tenant_parameters() -> None:
    doc = template()
    params = doc["Parameters"]
    assert params["Provider"]["AllowedValues"] == ["twilio", "plivo", "telnyx"]
    assert "AuthToken" not in params
    assert "TenantsJson" not in params
    assert params["StreamPublicBaseUrl"]["AllowedPattern"] == "^wss://.+"
    assert params["SecretsKmsKeyArns"]["Type"] == "CommaDelimitedList"
    assert "StreamTokenSecretSsmParameterArn" in params
    for name in (
        "UseAuthTokenSecret",
        "UseStreamTokenSecret",
        "UseTenantsJsonSecret",
        "UseAnySsmSecret",
        "UseSecretsKmsKeys",
    ):
        assert name in doc["Conditions"]

    resources = doc["Resources"]
    assert resources["SecretAccessPolicy"]["Condition"] == "UseAnySsmSecret"
    statements = resources["SecretAccessPolicy"]["Properties"]["PolicyDocument"]["Statement"]
    assert any("kms:Decrypt" in str(statement) for statement in statements)
    container = resources["TaskDefinition"]["Properties"]["ContainerDefinitions"][0]
    environment = container["Environment"]
    assert "AUTH_TOKEN" not in str(environment)
    assert "TENANTS_JSON" not in str(environment)
    expected = {"Name": "STREAM_PUBLIC_BASE_URL", "Value": {"Ref": "StreamPublicBaseUrl"}}
    assert expected in environment
    secrets = container["Secrets"]
    assert any("AUTH_TOKEN" in str(entry) for entry in secrets)
    assert any("STREAM_TOKEN_SECRET" in str(entry) for entry in secrets)
    assert any("TENANTS_JSON" in str(entry) for entry in secrets)


def test_ecs_streamer_template_has_https_listener_conditionally() -> None:
    doc = template()
    resources = doc["Resources"]
    assert resources["HttpsListener"]["Condition"] == "HasCertificate"
    assert resources["HttpsListener"]["Properties"]["Port"] == 443
    assert resources["HttpListener"]["Properties"]["Port"] == 80
    action = resources["HttpListener"]["Properties"]["DefaultActions"][0]
    assert action["Fn::If"][0] == "HasCertificate"
    assert action["Fn::If"][1]["Type"] == "redirect"
    assert action["Fn::If"][2]["Type"] == "forward"
    assert doc["Outputs"]["HttpsUrl"]["Condition"] == "HasCertificate"
