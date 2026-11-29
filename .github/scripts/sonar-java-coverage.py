"""Map JaCoCo source lines to repository files and merge shared workload hits."""

import sys
from collections import defaultdict
from pathlib import Path
from xml.etree import ElementTree as ET


def main():
    reports = Path(sys.argv[1])
    lines_by_path = defaultdict(dict)
    for report in sorted(reports.glob("coverage-java-*/jacoco.xml")):
        adapter = report.parent.name.removeprefix("coverage-java-")
        directories = {"bench/adapter": Path("java", adapter), "bench/workload": Path("java/common")}
        for package in ET.parse(report).getroot().findall("package"):
            for source in package.findall("sourcefile"):
                path = directories[package.attrib["name"]] / source.attrib["name"]
                if not path.is_file():
                    raise ValueError(f"Unknown source path: {path}")
                hits = lines_by_path[path]
                for line in source.findall("line"):
                    number = int(line.attrib["nr"])
                    hits[number] = hits.get(number, False) or int(line.attrib["ci"]) > 0
    root = ET.Element("coverage", version="1")
    for path, hits in sorted(lines_by_path.items()):
        file = ET.SubElement(root, "file", path=path.as_posix())
        for number, covered in sorted(hits.items()):
            ET.SubElement(file, "lineToCover", lineNumber=str(number), covered=str(covered).lower())
    ET.ElementTree(root).write(reports / "java.xml", encoding="utf-8", xml_declaration=True)


if __name__ == "__main__":
    main()
