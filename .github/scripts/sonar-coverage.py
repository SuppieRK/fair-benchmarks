"""Merge line coverage using paths relative to the checkout."""

import sys
from collections import defaultdict
from pathlib import Path
from xml.etree import ElementTree as ET


def java_lines(report):
    modules = {
        "bench/adapter": Path("java", report.parent.name),
        "bench/workload": Path("java/common"),
        "bench/runner": Path("harness/gatling"),
    }
    for package in ET.parse(report).getroot().findall("package"):
        name = package.attrib["name"]
        components = name.split("/")
        if any(part in ("", ".", "..") for part in components):
            raise ValueError(f"Unknown Java package: {name}")
        module = modules["/".join(components[:2])]
        for source in package.findall("sourcefile"):
            path = module / "src/main/java" / name / source.attrib["name"]
            for line in source.findall("line"):
                yield path, int(line.attrib["nr"]), int(line.attrib["ci"]) > 0


def python_lines(report):
    for source in ET.parse(report).iter("class"):
        path = Path(source.attrib["filename"])
        for line in source.findall("lines/line"):
            yield path, int(line.attrib["number"]), int(line.attrib["hits"]) > 0


def main():
    reports = Path(sys.argv[1])
    lines_by_path = defaultdict(dict)
    readers = {"jacoco.xml": java_lines, "python.xml": python_lines, "harness.xml": python_lines}
    for report in sorted(reports.glob("coverage-*/*/*/*.xml")):
        for path, number, covered in readers[report.name](report):
            if path.is_absolute() or not path.is_file():
                raise ValueError(f"Unknown source path: {path}")
            hits = lines_by_path[path]
            hits[number] = hits.get(number, False) or covered
    if not lines_by_path:
        raise ValueError("No coverage reports were found")

    root = ET.Element("coverage", version="1")
    for path, hits in sorted(lines_by_path.items()):
        file = ET.SubElement(root, "file", path=path.as_posix())
        for number, covered in sorted(hits.items()):
            ET.SubElement(file, "lineToCover", lineNumber=str(number), covered=str(covered).lower())
    ET.ElementTree(root).write(reports / "sonar.xml", encoding="utf-8", xml_declaration=True)


if __name__ == "__main__":
    main()
