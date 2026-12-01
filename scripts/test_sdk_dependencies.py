import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from verify_sdk_dependencies import APEX_GROUP, CORE, POLICY, RUNTIME_PROFILE_PATH, project_closure, verify


VERSION = "0.1.0-SNAPSHOT"
LEAK = "com.example:unexpected-library"


class SdkDependenciesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.runtime_profiles = json.loads(RUNTIME_PROFILE_PATH.read_text(encoding="utf-8"))
        self.publications = {name: self.write_publication(name) for name in POLICY}
        self.report = {
            "group": APEX_GROUP,
            "version": VERSION,
            "projects": {f":{name}": name for name in POLICY},
            "publications": list(self.publications.values()),
        }

    def write_publication(self, artifact):
        policy = POLICY[artifact]
        api = [f"{APEX_GROUP}:{dep}" for dep in policy.api]
        runtime = list(policy.external_runtime)
        pom_path = self.directory / f"{artifact}.pom"
        pom = ET.Element("project", xmlns="http://maven.apache.org/POM/4.0.0")
        for key, value in (("groupId", APEX_GROUP), ("artifactId", artifact),
                           ("version", VERSION), ("packaging", "aar")):
            ET.SubElement(pom, key).text = value
        dependencies = ET.SubElement(pom, "dependencies")
        for scope, coordinates in (("compile", api), ("runtime", runtime)):
            for coordinate in coordinates:
                group, name = coordinate.split(":")
                dep = ET.SubElement(dependencies, "dependency")
                for key, value in (("groupId", group), ("artifactId", name),
                                   ("version", VERSION if group == APEX_GROUP else "1.0.0"), ("scope", scope)):
                    ET.SubElement(dep, key).text = value
        ET.ElementTree(pom).write(pom_path, encoding="utf-8")

        metadata_path = self.directory / f"{artifact}.module"
        variants = []
        for usage, coordinates in (("java-api", api), ("java-runtime", api + runtime)):
            deps = []
            for coordinate in coordinates:
                group, name = coordinate.split(":")
                deps.append({"group": group, "module": name,
                             "version": {"requires": VERSION if group == APEX_GROUP else "1.0.0"}})
            variants.append({"name": usage, "attributes": {"org.gradle.category": "library",
                                                           "org.gradle.usage": usage}, "dependencies": deps})
        variants.append({"name": "sources", "attributes": {"org.gradle.category": "documentation",
                                                           "org.gradle.usage": "java-runtime"}})
        metadata_path.write_text(json.dumps({"component": {"group": APEX_GROUP, "module": artifact,
                                                            "version": VERSION}, "variants": variants}),
                                 encoding="utf-8")

        aar_path = self.directory / f"{artifact}.aar"
        self.write_aar(aar_path, f"com/apexads/sdk/{artifact}/Fixture.class")
        inherited = project_closure(artifact)
        external = self.runtime_profiles.get(policy.runtime_profile, [])
        return {"artifact": artifact, "pom": pom_path, "metadata": metadata_path, "aar": aar_path,
                "runtimeProjects": [f":{name}" for name in inherited], "runtimeExternal": sorted(external),
                "directExternal": runtime, "fileDependencies": []}

    def write_aar(self, path, class_name, embedded=None):
        classes = io.BytesIO()
        with zipfile.ZipFile(classes, "w") as archive:
            archive.writestr(class_name, b"fixture")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("classes.jar", classes.getvalue())
            if embedded:
                archive.writestr(embedded, b"unexpected binary")

    def assert_failure(self, *substrings):
        errors = "\n".join(verify(self.report))
        for substring in substrings:
            self.assertIn(substring, errors)

    def test_current_boundaries_accept_scoped_and_inherited_runtime_dependencies(self):
        self.assertEqual([], verify(self.report))

    def test_core_rejects_external_runtime_even_when_metadata_is_clean(self):
        self.publications[CORE]["runtimeExternal"].append(LEAK)
        self.assert_failure(f"{CORE} resolved external runtime dependencies: unexpected {LEAK}")

    def test_feature_cannot_inherit_wallet_dependency(self):
        self.publications["apex-sdk-video"]["runtimeProjects"].append(":apex-sdk-wallet")
        self.assert_failure("apex-sdk-video resolved runtime projects: unexpected :apex-sdk-wallet")

    def test_optional_feature_rejects_new_direct_external_dependency(self):
        self.publications["apex-sdk-wallet"]["directExternal"].append(LEAK)
        self.assert_failure(f"apex-sdk-wallet direct external runtime dependencies: unexpected {LEAK}")

    def test_optional_feature_rejects_new_transitive_dependency(self):
        self.publications["apex-sdk-video"]["runtimeExternal"].append(LEAK)
        self.assert_failure(f"apex-sdk-video resolved external runtime dependencies: unexpected {LEAK}")

    def test_wallet_dependency_must_not_become_maven_compile_dependency(self):
        path = self.publications["apex-sdk-wallet"]["pom"]
        path.write_text(path.read_text().replace("<scope>runtime</scope>", "<scope>compile</scope>"))
        self.assert_failure("Maven POM compile dependencies: unexpected com.google.android.gms:play-services-pay",
                            "Maven POM runtime dependencies: missing com.google.android.gms:play-services-pay")

    def test_gradle_metadata_dependency_cannot_bypass_pom(self):
        path = self.publications[CORE]["metadata"]
        document = json.loads(path.read_text())
        document["variants"][0]["dependencies"].append({"group": "com.example", "module": "unexpected-library",
                                                        "version": {"requires": "1.0.0"}})
        path.write_text(json.dumps(document))
        self.assert_failure(f"{CORE} Gradle metadata java-api: unexpected {LEAK}")

    def test_local_and_embedded_binaries_cannot_bypass_metadata(self):
        publication = self.publications["apex-sdk-measurement"]
        publication["fileDependencies"].append("partner.aar")
        self.write_aar(publication["aar"], "com/vendor/Embedded.class", "libs/vendored.jar")
        self.assert_failure("local runtime files: unexpected partner.aar",
                            "unexpected embedded binaries: libs/vendored.jar",
                            "outside the Apex SDK namespace: com/vendor/Embedded.class")

    def test_duplicate_sdk_class_in_two_aars_is_rejected(self):
        self.write_aar(self.publications["apex-sdk-wallet"]["aar"],
                       f"com/apexads/sdk/{CORE}/Fixture.class")
        self.assert_failure(f"is already packaged by {CORE}")

    def test_missing_metadata_variant_or_artifact_fails_closed(self):
        path = self.publications[CORE]["metadata"]
        document = json.loads(path.read_text())
        document["variants"].pop(1)
        path.write_text(json.dumps(document))
        self.publications["apex-sdk-wallet"]["aar"].unlink()
        self.report["publications"].remove(self.publications["apex-sdk-integrity"])
        self.assert_failure("Gradle metadata usages: missing java-runtime", "apex-sdk-wallet aar: could not verify",
                            "Published SDK artifacts: missing apex-sdk-integrity")


if __name__ == "__main__":
    unittest.main()
