#!/usr/bin/env python3
"""
Hiter staticni pregled kode plugina (pod 1 s), pozene ga hook po vsakem urejanju.

Preveri:
  1. vroce odseke (med // PERF-HOT-BEGIN in // PERF-HOT-END), ki tecejo v vsakem frame-u:
     brez alokacij, branja GL stanja, prevajanja shaderjev, logiranja, I/O in zaklepanja;
  2. da so markerji v parih;
  3. da je velikost uniform polja v shaderju enaka kMaxLayers;
  4. znake, ki jih editorji oznacijo kot zamenljive z ASCII (en/em dash, minus, krive narekovaje, NBSP).

Zagon:
    python3 tools/perf_lint.py [datoteke ...]    (brez argumentov: vse izvorne datoteke plugina)
Izhodna koda 0 = vse v redu, 2 = krsitve (izpisane na stderr).
"""

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_SRC = os.path.join(ROOT, "ffgl", "LightPassMixer", "src")
DEFAULT_FILES = [os.path.join(PLUGIN_SRC, f) for f in sorted(os.listdir(PLUGIN_SRC))
                 if f.endswith((".cpp", ".h"))]

# (vzorec, razlog) za vroce odseke
HOT_FORBIDDEN = [
    (r"\bnew\b|\bmalloc\s*\(|\bcalloc\s*\(|\brealloc\s*\(", "heap allocation"),
    (r"std::(string|vector|map|unordered_map|shared_ptr|function)\b|make_shared|make_unique|std::to_string",
     "allocating std type"),
    (r"\.(push_back|emplace_back|resize|reserve|insert)\s*\(", "container growth (allocation)"),
    (r"\bglGet[A-Z]\w*\s*\(", "GL state query (pipeline stall)"),
    (r"\bgl(ReadPixels|Finish|Flush)\s*\(", "GPU sync / readback"),
    (r"\bgl(TexImage\w*|TexStorage\w*|Gen\w+|BufferData|DeleteTextures|DeleteBuffers)\s*\(",
     "GPU allocation (only in cold paths)"),
    (r"\bgl(CompileShader|LinkProgram|ShaderSource|CreateShader|CreateProgram)\s*\(", "shader compile"),
    (r"LogToHost|\bprintf\s*\(|\bfprintf\s*\(|std::cout|std::cerr|NSLog", "logging"),
    (r"\bfopen\s*\(|fstream|::open\s*\(|::read\s*\(|\bmmap\s*\(", "file I/O"),
    (r"lock_guard|unique_lock|\.lock\s*\(\)|\bsleep\s*\(|usleep|this_thread", "locking / sleeping"),
]

# Marker mora biti samostojna vrstica (omemba v komentarju ne steje)
HOT_BEGIN = re.compile(r"^\s*//\s*PERF-HOT-BEGIN\s*$")
HOT_END = re.compile(r"^\s*//\s*PERF-HOT-END\s*$")
CONFUSABLE = re.compile("[" + "".join(chr(c) for c in (0x2013, 0x2014, 0x2212, 0x2018, 0x2019, 0x201C, 0x201D, 0x00A0, 0x202F)) + "]")


# Tokenizer za C++: pregleda besedilo od leve proti desni in v enem prehodu prepozna raw nize,
# navadne nize, znakovne literale, // in /* */ komentarje. Nize zamenja s "", komentarje s
# presledki (nove vrstice ostanejo, stevilke vrstic se ujemajo). Tako "/*" v nizu ne zacne
# komentarja in "//" v nizu ne odreze kode.
TOKEN = re.compile(
    r'R"(?P<d>[^()\\ ]{0,16})\((?:.|\n)*?\)(?P=d)"'   # raw niz R"x(...)x"
    r'|"(?:\\.|[^"\\\n])*"'                            # niz
    r"|(?<![\w])'(?:\\.|[^'\\\n]){1,4}'"              # znakovni literal (ne locilo stevk 1'000)
    r"|//[^\n]*"                                           # vrsticni komentar
    r"|/\*(?:.|\n)*?\*/"                                 # blocni komentar
)


def strip_code(text):
    def repl(m):
        t = m.group(0)
        if t.startswith("//") or t.startswith("/*"):
            return re.sub(r"[^\n]", " ", t)
        return '""' + "\n" * t.count("\n")
    return TOKEN.sub(repl, text)


def lint(path):
    errors = []
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
        lines = raw.split("\n")
    except (OSError, UnicodeDecodeError) as exc:
        return ["%s: cannot read (%s)" % (path, exc)]
    rel = os.path.relpath(path, ROOT)

    for n, line in enumerate(lines, 1):
        if CONFUSABLE.search(line):
            errors.append("%s:%d: confusable character (use ASCII - and straight quotes)" % (rel, n))

    if path.endswith((".cpp", ".h", ".mm")) and PLUGIN_SRC in os.path.abspath(path):
        code_lines = strip_code(raw).split("\n")
        hot = False
        begin_line = 0
        for n, line in enumerate(lines, 1):
            if HOT_BEGIN.match(line):
                if hot:
                    errors.append("%s:%d: nested PERF-HOT-BEGIN" % (rel, n))
                hot, begin_line = True, n
                continue
            if HOT_END.match(line):
                if not hot:
                    errors.append("%s:%d: PERF-HOT-END without BEGIN" % (rel, n))
                hot = False
                continue
            if hot:
                code = code_lines[n - 1]
                for pat, why in HOT_FORBIDDEN:
                    if re.search(pat, code):
                        errors.append("%s:%d: hot path: %s: %s" % (rel, n, why, line.strip()))
        if hot:
            errors.append("%s:%d: PERF-HOT-BEGIN without END" % (rel, begin_line))

        text = "\n".join(lines)
        m = re.search(r"uniform\s+vec4\s+uLights\s*\[\s*(\d+)\s*\]", text)
        if m:
            hdr = os.path.join(PLUGIN_SRC, "LightPassMixer.h")
            with open(hdr, encoding="utf-8") as fh:
                k = re.search(r"kMaxLayers\s*=\s*(\d+)", fh.read())
            if k and k.group(1) != m.group(1):
                errors.append("%s: uLights[%s] does not match kMaxLayers=%s" % (rel, m.group(1), k.group(1)))
    return errors


def main():
    files = [os.path.abspath(f) for f in sys.argv[1:]] or DEFAULT_FILES
    errors = []
    for f in files:
        if os.path.isfile(f):
            errors += lint(f)
    if errors:
        sys.stderr.write("perf_lint: %d problem(s)\n" % len(errors) + "\n".join(errors) + "\n")
        return 2
    print("perf_lint: OK (%d file(s))" % len(files))
    return 0


sys.exit(main())
