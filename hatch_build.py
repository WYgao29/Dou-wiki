"""Include a reproducible package manifest without writing to the checkout."""

import json
import runpy
from pathlib import Path
from tempfile import TemporaryDirectory

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version, build_data):
        if version == "editable":
            return
        package = Path(self.root) / "src/douyin_wiki"
        build = runpy.run_path(str(package / "build_info.py"))
        manifest = build["package_manifest"](package)
        self.temporary = TemporaryDirectory(prefix="douyin-wiki-build-")
        output = Path(self.temporary.name) / build["MANIFEST"]
        output.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        relative = f"douyin_wiki/{output.name}"
        if self.target_name == "sdist":
            relative = f"src/{relative}"
        build_data["force_include"][str(output)] = relative

    def finalize(self, version, build_data, artifact_path):
        if version != "editable":
            self.temporary.cleanup()
