"""Verify the dependencies and binary contents shipped to Apex SDK consumers."""

import argparse
import io
import json
import sys
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path


APEX_GROUP = "net.apexsdk"
POM_NS = {"m": "http://maven.apache.org/POM/4.0.0"}
RUNTIME_PROFILE_PATH = Path(__file__).resolve().parents[1] / "gradle/sdk-runtime-dependencies.json"


@dataclass(frozen=True)
class PublicationPolicy:
    api: tuple[str, ...] = ()
    external_runtime: tuple[str, ...] = ()
    runtime_profile: str | None = None


CORE = "apex-sdk-core"
APPCOMPAT = "androidx.appcompat:appcompat"
POLICY = {
    CORE: PublicationPolicy(),
    "apex-sdk-banner": PublicationPolicy((CORE,)),
    "apex-sdk-interstitial": PublicationPolicy((CORE, "apex-sdk-banner"), (APPCOMPAT,), "appcompat"),
    "apex-sdk-native": PublicationPolicy((CORE,), (APPCOMPAT,), "appcompat"),
    "apex-sdk-conversational": PublicationPolicy(("apex-sdk-native",), (APPCOMPAT,), "appcompat"),
    "apex-sdk-video": PublicationPolicy(
        (CORE,), (APPCOMPAT, "androidx.media3:media3-exoplayer", "androidx.media3:media3-ui"), "video",
    ),
    "apex-sdk-inappbidding": PublicationPolicy((CORE,)),
    "apex-sdk-appopen": PublicationPolicy(("apex-sdk-interstitial",), runtime_profile="appcompat"),
    "apex-sdk-wallet": PublicationPolicy((CORE,), ("com.google.android.gms:play-services-pay",), "wallet"),
    "apex-sdk-measurement": PublicationPolicy((CORE,)),
    "apex-sdk-integrity": PublicationPolicy((CORE,), ("com.google.android.play:integrity",), "integrity"),
    "apex-adapter-admob": PublicationPolicy(
        (CORE, "apex-sdk-banner", "apex-sdk-interstitial", "apex-sdk-video"), runtime_profile="video",
    ),
}


def compare(label, actual, expected, errors):
    actual = set(actual)
    expected = set(expected)
    unexpected = actual - expected
    missing = expected - actual
    if unexpected:
        errors.append(f"{label}: unexpected {', '.join(sorted(unexpected))}")
    if missing:
        errors.append(f"{label}: missing {', '.join(sorted(missing))}")


def verify_pom(path, artifact, version, api, runtime, errors):
    root = ET.parse(path).getroot()
    label = f"{artifact} Maven POM"
    actual = tuple(root.findtext(f"m:{key}", namespaces=POM_NS)
                   for key in ("groupId", "artifactId", "version", "packaging"))
    if actual != (APEX_GROUP, artifact, version, "aar"):
        errors.append(f"{label}: expected coordinates {APEX_GROUP}:{artifact}:{version} (aar), got {actual}")

    scopes = {"compile": [], "runtime": []}
    for dep in root.findall("m:dependencies/m:dependency", POM_NS):
        group, name, dep_version = (dep.findtext(f"m:{key}", namespaces=POM_NS)
                                    for key in ("groupId", "artifactId", "version"))
        coordinate = f"{group}:{name}"
        scope = dep.findtext("m:scope", default="compile", namespaces=POM_NS)
        optional = dep.findtext("m:optional", default="false", namespaces=POM_NS)
        if scope in scopes and optional == "false":
            scopes[scope].append(coordinate)
        else:
            errors.append(f"{label}: unsupported scope or optional flag on {coordinate} ({scope}, {optional})")
        if not dep_version or (group == APEX_GROUP and dep_version != version):
            errors.append(f"{label}: unexpected dependency version for {coordinate}: {dep_version}")
    if root.findall("m:dependencyManagement/m:dependencies/m:dependency", POM_NS):
        errors.append(f"{label}: unexpected dependency management entries")
    compare(f"{label} compile dependencies", scopes["compile"], api, errors)
    compare(f"{label} runtime dependencies", scopes["runtime"], runtime, errors)


def verify_metadata(path, artifact, version, api, runtime, errors):
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    label = f"{artifact} Gradle metadata"
    component = document["component"]
    if (component["group"], component["module"], component["version"]) != (APEX_GROUP, artifact, version):
        errors.append(f"{label}: expected coordinates {APEX_GROUP}:{artifact}:{version}")

    usages = {"java-api": api, "java-runtime": api | runtime}
    seen = set()
    for variant in document["variants"]:
        attributes = variant["attributes"]
        if attributes.get("org.gradle.category") == "documentation":
            continue
        usage = attributes.get("org.gradle.usage")
        variant_label = f"{label} {variant['name']}"
        if usage not in usages or attributes.get("org.gradle.category") != "library":
            errors.append(f"{variant_label}: unexpected published variant")
            continue
        seen.add(usage)
        dependencies = variant.get("dependencies", [])
        compare(variant_label, (f"{dep['group']}:{dep['module']}" for dep in dependencies), usages[usage], errors)
        if variant.get("dependencyConstraints") or "available-at" in variant:
            errors.append(f"{variant_label}: unexpected dependency constraints or redirected variant")
        for dep in dependencies:
            declared = dep.get("version", {})
            if not declared or (dep["group"] == APEX_GROUP and declared != {"requires": version}):
                errors.append(f"{variant_label}: unexpected dependency version for {dep['group']}:{dep['module']}: {declared}")
    compare(f"{label} usages", seen, usages, errors)


def verify_aar(path, artifact, owners, errors):
    label = f"{artifact} AAR"
    with zipfile.ZipFile(path) as archive:
        entries = archive.namelist()
        embedded = [name for name in entries if name != "classes.jar"
                    and name.lower().endswith((".jar", ".aar", ".dex", ".so"))]
        if embedded:
            errors.append(f"{label}: unexpected embedded binaries: {', '.join(sorted(embedded))}")
        if entries.count("classes.jar") != 1:
            errors.append(f"{label}: expected exactly one classes.jar")
            return
        with zipfile.ZipFile(io.BytesIO(archive.read("classes.jar"))) as classes:
            names = [name for name in classes.namelist() if name.endswith(".class")]

    if not names:
        errors.append(f"{label}: classes.jar contains no class files")
    foreign = sorted(name for name in names if not name.startswith("com/apexads/sdk/"))
    if foreign:
        sample = ", ".join(foreign[:10])
        errors.append(f"{label}: {len(foreign)} class(es) outside the Apex SDK namespace: {sample}")
    for name in sorted(set(names) - set(foreign)):
        previous = owners.setdefault(name, artifact)
        if previous != artifact:
            errors.append(f"{label}: {name} is already packaged by {previous}")


def project_closure(artifact):
    dependencies = set()
    pending = list(POLICY[artifact].api)
    while pending:
        dependency = pending.pop()
        if dependency not in dependencies:
            dependencies.add(dependency)
            pending.extend(POLICY[dependency].api)
    return dependencies


def verify(report):
    errors = []
    runtime_profiles = json.loads(RUNTIME_PROFILE_PATH.read_text(encoding="utf-8"))
    projects = report["projects"]
    publications = report["publications"]
    artifacts = [item["artifact"] for item in publications]
    compare("Published SDK artifacts", artifacts, POLICY, errors)
    compare("SDK project coordinates", projects.values(), POLICY, errors)
    if len(set(artifacts)) != len(artifacts) or len(set(projects.values())) != len(projects):
        errors.append("SDK project coordinates and publications must be unique")
    if report["group"] != APEX_GROUP:
        errors.append(f"SDK publication group must be {APEX_GROUP}, got {report['group']}")

    version = report["version"]
    owners = {}
    for item in publications:
        artifact = item["artifact"]
        if artifact not in POLICY:
            continue
        policy = POLICY[artifact]
        api = {f"{APEX_GROUP}:{name}" for name in policy.api}
        runtime = set(policy.external_runtime)
        inherited = project_closure(artifact)
        allowed_projects = {path for path, name in projects.items() if name in inherited}
        compare(f"{artifact} resolved runtime projects", item["runtimeProjects"], allowed_projects, errors)
        compare(f"{artifact} direct external runtime dependencies", item["directExternal"], runtime, errors)
        expected_external = () if policy.runtime_profile is None else runtime_profiles[policy.runtime_profile]
        compare(f"{artifact} resolved external runtime dependencies", item["runtimeExternal"],
                expected_external, errors)
        compare(f"{artifact} local runtime files", item["fileDependencies"], (), errors)

        checks = (
            ("pom", lambda path: verify_pom(path, artifact, version, api, runtime, errors)),
            ("metadata", lambda path: verify_metadata(path, artifact, version, api, runtime, errors)),
            ("aar", lambda path: verify_aar(path, artifact, owners, errors)),
        )
        for kind, check in checks:
            try:
                check(item[kind])
            except (OSError, ValueError, KeyError, TypeError, ET.ParseError, zipfile.BadZipFile) as error:
                errors.append(f"{artifact} {kind}: could not verify {item.get(kind, '<missing>')}: {error}")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="publication inputs generated by Gradle")
    args = parser.parse_args()
    try:
        report = json.loads(args.report.read_text(encoding="utf-8"))
        errors = verify(report)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Could not verify SDK publication report: {error}", file=sys.stderr)
        return 1
    if errors:
        print("SDK dependency boundary failed:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    print(f"SDK dependency boundary verified for {len(report['publications'])} release AARs ({report['version']}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
