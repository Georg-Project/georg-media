# SPDX-License-Identifier: AGPL-3.0-only
"""Offline structure checks for the Dial-a-Sermon deployment assets."""

import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
TEMPLATE = ROOT / "deploy" / "aws" / "dial-a-sermon.yaml"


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


def test_dial_a_sermon_template_security_and_runtime() -> None:
    doc = template()
    params = doc["Parameters"]
    assert params["Provider"]["AllowedValues"] == ["twilio", "plivo", "telnyx"]
    assert "Telnyx Ed25519 Public Key" in params["AuthToken"]["Description"]
    assert params["AuthToken"]["NoEcho"] is True
    assert params["ManifestUrl"]["AllowedPattern"] == "^https://.+"
    function = doc["Resources"]["Function"]["Properties"]
    assert function["Runtime"] == "python3.12"
    assert function["Handler"] == "georg.dial_a_sermon.lambda_handler.handler"
    assert function["Environment"]["Variables"]["PROVIDER"] == {"Ref": "Provider"}
    assert "ReservedConcurrentExecutions" not in function
    url = doc["Resources"]["FunctionUrl"]["Properties"]
    assert url["AuthType"] == "NONE"
    permission = doc["Resources"]["FunctionUrlPublicPermission"]["Properties"]
    assert permission["FunctionUrlAuthType"] == "NONE"
    invoke = doc["Resources"]["FunctionUrlInvokePermission"]["Properties"]
    assert invoke["Action"] == "lambda:InvokeFunction"
    assert invoke["InvokedViaFunctionUrl"] is True
    role = doc["Resources"]["FunctionRole"]["Properties"]
    assert role["ManagedPolicyArns"] == [
        "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
    ]


def test_packaging_helper_builds_zero_dependency_zip(tmp_path: Path) -> None:
    import package_dial_a_sermon as packager

    output = tmp_path / "dial-a-sermon.zip"
    count = packager.build_zip(ROOT, output)
    assert count >= 5
    with zipfile.ZipFile(output) as archive:
        names = set(archive.namelist())
        assert "georg/__init__.py" in names
        assert "georg/dial_a_sermon/lambda_handler.py" in names
        assert not any(name.endswith(".dist-info/METADATA") for name in names)
        source = archive.read("georg/dial_a_sermon/lambda_handler.py").decode()
        compile(source, "lambda_handler.py", "exec")
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "import georg.dial_a_sermon.lambda_handler; "
            "import georg.dial_a_sermon.stream_server",
            str(output),
        ],
        check=True,
    )
