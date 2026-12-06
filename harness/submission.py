"""Check the layout and declared inputs of an adapter before building it."""

import ast
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree

BENCH_ENV = {
    "PORT",
    "BENCH_FIXTURE_DIR",
    "BENCH_SIGNING_KEY_FILE",
    "BENCH_UPLOAD_DIR",
    "BENCH_SPOOL_DIR",
}
POM_NS = "{http://maven.apache.org/POM/4.0.0}"
JAVA_SOURCE = Path("src/main/java/bench/adapter")
JAVA_LEADING_TRIVIA = re.compile(r"(?:\s+|//[^\r\n]*|/\*[\s\S]*?\*/)*+")
JAVA_PACKAGE = re.compile(r"package\s+([\w$]+(?:\s*\.\s*[\w$]+)*)\s*;")
JAVA_UNICODE_ESCAPE = re.compile(r"\\u+[\da-fA-F]{4}", re.ASCII)
JAVA_ENV = re.compile(r'\bSystem\s*(?:\.\s*getenv\s*\(\s*(?:"([^"]+)"\s*\))?|::\s*getenv)')
JAVA_REVIEW = re.compile(
    r"\b(?:ProcessBuilder|ProcessHandle|URLClassLoader|ClassLoader|Unsafe|"
    r"setAccessible|privateLookupIn|synchronized|javax\.crypto|MessageDigest|"
    r"System\s*\.\s*(?:load(?:Library)?|setProperty|setProperties|setSecurityManager)|"
    r"Thread\s*\.\s*(?:ofVirtual|setDefaultUncaughtExceptionHandler)|"
    r"Executors\s*\.\s*newVirtualThreadPerTaskExecutor)\b|\.\s*exec\s*\("
)
METADATA = re.compile(r"""(website|repository):\s*(?:"([^"]+)"|'([^']+)'|([^\s#]+))\s*(?:#.*)?""")
POM_SHAPE = {
    "project": ("modelVersion", "parent", "artifactId", "version", "dependencies"),
    "parent": ("groupId", "artifactId", "version"),
    "dependency": ("groupId", "artifactId", "version", "exclusions?"),
    "exclusion": ("groupId", "artifactId"),
}
POM_LISTS = {"dependencies": "dependency", "exclusions": "exclusion"}


def adapter_files(directory):
    root = directory.parent.parent
    tracked = set()
    if (root / ".git").exists():
        tracked = {
            Path(name).relative_to(directory.relative_to(root))
            for name in subprocess.check_output(
                ["git", "-C", root, "ls-files", "-z", "--", directory.relative_to(root)],
                text=True,
                encoding="utf-8",
            ).split("\0")
            if name
        }
    return tracked | {
        path.relative_to(directory)
        for path in directory.rglob("*")
        if (path.is_file() or path.is_symlink())
        and not {"target", "__pycache__"}.intersection(path.relative_to(directory).parts)
    }


def check_layout(directory, language, *, manifest="requirements.txt"):
    if directory.is_symlink():
        raise ValueError(f"Adapter directory must not be a symlink: {directory}")
    files = adapter_files(directory)
    required = (
        {Path("pom.xml"), JAVA_SOURCE / "Main.java"}
        if language == "java"
        else {Path(manifest), Path("app.py")}
    ) | {Path("metadata.yaml")}
    if missing := required - files:
        raise ValueError(f"Missing submission files: {', '.join(sorted(map(str, missing)))}")
    for path in sorted(files):
        source = directory / path
        if source.is_symlink() or source.resolve() != source.absolute():
            raise ValueError(f"Symlinks are disallowed in submissions: {source}")
        if path in required:
            continue
        if not (language == "java" and path.is_relative_to(JAVA_SOURCE) and path.suffix == ".java"):
            raise ValueError(f"Unexpected submission file: {source}")
    return files


def check_metadata(file):
    seen = set()
    for line in file.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        field = METADATA.fullmatch(line)
        if field is None or field[1] in seen:
            raise ValueError(f"Expected unique website or repository URL fields in {file}: {line}")
        seen.add(field[1])
        url = urlsplit(next(value for value in field.groups()[1:] if value))
        if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None:
            raise ValueError(f"Expected a public HTTP(S) URL for {field[1]} in {file}")
    if not seen:
        raise ValueError(f"Provide a website or repository URL in {file}")


def pom_tag(element):
    return element.tag.removeprefix(POM_NS)


def check_pom_element(element, file):
    tag = pom_tag(element)
    if element.tag != POM_NS + tag or element.attrib:
        raise ValueError(f"Unexpected element or attribute on {tag} in {file}")
    if tag in POM_LISTS:
        expected = POM_LISTS[tag]
        valid = len(element) > 0 and all(pom_tag(child) == expected for child in element)
    elif tag in POM_SHAPE:
        required = {field for field in POM_SHAPE[tag] if not field.endswith("?")}
        allowed = {field.rstrip("?") for field in POM_SHAPE[tag]}
        children = {pom_tag(child) for child in element}
        valid = required <= children <= allowed and len(children) == len(element)
    else:
        valid = not len(element) and bool((element.text or "").strip())
    if not valid:
        raise ValueError(f"Unexpected {tag} shape in {file}")
    for child in element:
        check_pom_element(child, file)


def check_pom(file, adapter):
    source = file.read_text(encoding="utf-8")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", source):
        raise ValueError(f"XML entities and DTDs are disallowed in {file}")
    try:
        pom = ElementTree.fromstring(source)
    except ElementTree.ParseError as error:
        raise ValueError(f"Invalid POM {file}: {error}") from error
    if pom.tag != POM_NS + "project":
        raise ValueError(f"Expected Maven project in {file}")
    check_pom_element(pom, file)
    parent = pom.find(POM_NS + "parent")
    coordinates = tuple(parent.findtext(POM_NS + field).strip() for field in POM_SHAPE["parent"])
    if coordinates != ("bench.java", "benchmark-parent", "1"):
        raise ValueError(f"Expected the shared Maven parent in {file}")
    if pom.findtext(POM_NS + "artifactId").strip() != adapter:
        raise ValueError(f"Maven artifactId must match adapter directory {adapter!r}")
    check_pom_versions(pom, file)


def check_pom_versions(pom, file):
    direct = pom.findtext(POM_NS + "version").strip()
    versions = [
        dependency.findtext(POM_NS + "version").strip()
        for dependency in pom.findall(f"./{POM_NS}dependencies/{POM_NS}dependency")
    ]
    for version in [direct, *(item for item in versions if item != "${project.version}")]:
        if not re.fullmatch(r"\d[\w.+-]*", version, flags=re.ASCII) or version.endswith(
            "-SNAPSHOT"
        ):
            raise ValueError(f"Expected exact release versions in {file}: {version}")


def check_env(file, keys):
    for key in keys:
        if key not in BENCH_ENV:
            raise ValueError(f"Unapproved environment access in {file}: {key or 'dynamic lookup'}")


def check_java_source(file):
    source = file.read_text(encoding="utf-8")
    check_java_package(file, source)
    if re.search(r"\bimport\s+static\s+java\.lang\.System\s*\.\s*(?:getenv|\*)", source):
        raise ValueError(f"Read environment variables directly via System.getenv in {file}")
    check_env(file, (match[1] for match in JAVA_ENV.finditer(source)))
    for number, line in enumerate(source.splitlines(), 1):
        if match := JAVA_REVIEW.search(line):
            java_warning(file, number, match[0])


def check_java_package(file, source):
    start = JAVA_LEADING_TRIVIA.match(source).end()
    package = JAVA_PACKAGE.match(source, start)
    if package and not JAVA_UNICODE_ESCAPE.search(source[: package.end()]):
        name = re.sub(r"\s+", "", package[1])
        if name == "bench.adapter" or name.startswith("bench.adapter."):
            return
    raise ValueError(f"{file} must declare package bench.adapter or a subpackage")


def java_warning(file, number, call):
    message = f"Review Java call: {call}"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        path = file.relative_to(os.environ["GITHUB_WORKSPACE"]).as_posix()
        for character, escape in (
            ("%", "%25"),
            ("\r", "%0D"),
            ("\n", "%0A"),
            (",", "%2C"),
            (":", "%3A"),
        ):
            path = path.replace(character, escape)
        print(f"::warning file={path},line={number}::{message}")
    else:
        print(f"{file}:{number}: {message}")


def check_python_source(file):
    try:
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
    except SyntaxError as error:
        raise ValueError(f"{file}:{error.lineno}: {error.msg}") from error
    accessors = {"environ", "environb", "getenv", "getenvb"}
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node, parent in parents.items():
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "os"
            and any(name.name in accessors or name.name == "*" for name in node.names)
        ):
            raise ValueError(f"Read environment variables directly via os.environ in {file}")
        if isinstance(node, ast.Attribute) and node.attr in accessors:
            check_env(file, [python_env_key(node, parent, parents.get(parent))])


def python_env_key(access, parent, caller):
    key = None
    if (
        isinstance(parent, ast.Subscript)
        and parent.value is access
        and isinstance(parent.ctx, ast.Load)
    ):
        key = parent.slice
    elif isinstance(parent, ast.Call) and parent.func is access and parent.args:
        key = parent.args[0]
    elif (
        access.attr == "environ"
        and isinstance(parent, ast.Attribute)
        and parent.attr == "get"
        and isinstance(caller, ast.Call)
        and caller.func is parent
        and caller.args
    ):
        key = caller.args[0]
    return key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else None


def check_submission(directory, language, *, manifest="requirements.txt"):
    files = check_layout(directory, language, manifest=manifest)
    check_metadata(directory / "metadata.yaml")
    if language == "java":
        check_pom(directory / "pom.xml", directory.name)
        for source in sorted(path for path in files if path.suffix == ".java"):
            check_java_source(directory / source)
    else:
        check_python_source(directory / "app.py")


def check_compiled_classes(directory):
    packages = (Path("bench/adapter"), Path("bench/workload"))
    for file in directory.rglob("*.class"):
        relative = file.relative_to(directory)
        if not any(relative.is_relative_to(package) for package in packages):
            raise ValueError(f"Compiled class is outside bench.adapter or bench.workload: {file}")
