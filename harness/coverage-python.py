"""Collect coverage in the isolated adapter interpreter during conformance."""

import runpy
import sys


def main():
    tool_path, data_file, source = sys.argv[1:]
    sys.path.append(tool_path)
    from coverage import Coverage

    report = Coverage(data_file=data_file, data_suffix=True, include=[source], config_file=False)
    sys.argv = [source]
    try:
        with report.collect():
            runpy.run_path(source, run_name="__main__")
    finally:
        report.save()


if __name__ == "__main__":
    main()
