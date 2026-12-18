{ pkgs }:
let
  source = pkgs.lib.fileset.toSource {
    root = ../.;
    fileset = pkgs.lib.fileset.difference (pkgs.lib.fileset.fileFilter (
      file:
      builtins.any file.hasExt [
        "nix"
        "sh"
        "py"
        "go"
        "toml"
        "json"
        "yml"
        "yaml"
        "js"
        "mjs"
      ]
    ) ../.) (pkgs.lib.fileset.maybeMissing ../.agents);
  };
in
import ../tests/upgrade.nix
  {
    inherit pkgs;
    job = "lint";
    warnings = {
      nixfmt = "Nix formatting differs";
      gofmt = "Go formatting differs";
      shellcheck = "ShellCheck reported issues";
      ruff = "Ruff reported issues";
    };
  }
  (
    mode:
    pkgs.runCommand "source-lint"
      {
        nativeBuildInputs = with pkgs; [
          actionlint
          shellcheck
          nixfmt
          go
          ruff
          nodejs
          (python3.withPackages (p: [ p.pyyaml ]))
        ];
      }
      ''
        cd ${source}
        actionlint .github/workflows/*.yml
        python3 - "$out" <<'PY'
        import json
        from pathlib import Path
        from runpy import run_path
        import subprocess
        import sys
        import tomllib
        import yaml

        checks = run_path("${mode.module}")["checks"]

        def lint(tool, *args):
            result = subprocess.run([tool, *args], stdout=subprocess.PIPE, text=True)
            if result.returncode != 1:
                result.check_returncode()
                return
            issues = json.loads(result.stdout)
            if not issues or not isinstance(issues, list):
                result.check_returncode()
            for issue in issues:
                code = issue["code"]
                if tool == "ruff" and (not code or code in {"invalid-syntax", "E902"}):
                    result.check_returncode()
                if tool == "shellcheck" and (type(code) is not int or code in {1072, 1073}):
                    result.check_returncode()
            print(result.stdout)
            checks.expect(False, tool)

        scripts = []
        for path in Path('.').rglob('*'):
            if path.suffix == '.py':
                compile(path.read_bytes(), str(path), 'exec')
            elif path.suffix == '.sh':
                parsed = subprocess.run(['bash', '-n', path], check=True, stderr=subprocess.PIPE)
                if parsed.stderr:
                    raise SyntaxError(f"Bash parser reported a diagnostic in {path}")
                scripts.append(path)
            elif path.suffix == '.nix':
                source = path.read_bytes()
                formatted = subprocess.check_output(['nixfmt', '--filename', path, '-'], input=source)
                checks.expect(source == formatted, 'nixfmt', str(path))
            elif path.suffix in {'.js', '.mjs'}:
                subprocess.run(['node', '--check', path], check=True)
            elif path.suffix == '.json':
                json.loads(path.read_text())
            elif path.suffix == '.toml':
                tomllib.loads(path.read_text())
            elif path.suffix in {'.yaml', '.yml'}:
                list(yaml.safe_load_all(path.read_text()))

        files = subprocess.check_output(['gofmt', '-l', 'scripts/network/route-regex'], text=True)
        checks.expect(not files, 'gofmt', files)
        lint('shellcheck', '--shell=bash', '--format=json', *scripts)
        lint('ruff', 'check', '--no-cache', '--select', 'E4,E7,E9,F,B023,RUF100', '--output-format=json', '.')
        ${pkgs.lib.optionalString mode.upgrade ''
          Path(sys.argv[1]).mkdir()
          checks.write(sys.argv[1])
        ''}
        PY
        touch "$out"
      ''
  )
