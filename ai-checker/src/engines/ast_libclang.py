META = {"descr": "libclang AST: per-function units with a precise "
                 "declaration slice; chunk fallback on unparsable files",
        "langs": ("c", "cpp"), "needs_flags": True}

class Engine:
    def __init__(self, ctx):
        try:
            from clang import cindex
        except ImportError as exc:
            raise ImportError("libclang missing: uv add libclang") from exc
        self.cx = cindex
        self.ctx = ctx
        self.idx = cindex.Index.create()
        self.stat = {"units_planned": 0, "files_parsed": 0,
                     "files_fallback": 0, "diag_errors": 0,
                     "context_chars": 0, "payload_chars": 0}

    def _flags(self):
        # -I из инвентаря (все include-каталоги) + ast.extra_flags + -std
        ...

    def _index_file(self, path):
        tu = self.idx.parse(str(path), args=self._flags(),
                            options=self.cx.TranslationUnit
                                    .PARSE_DETAILED_PROCESSING_RECORD
                                  | self.cx.TranslationUnit.PARSE_INCOMPLETE)
        fatal = [d for d in tu.diagnostics
                 if d.severity >= self.cx.Diagnostic.Fatal]
        self.stat["diag_errors"] += sum(
            1 for d in tu.diagnostics
            if d.severity >= self.cx.Diagnostic.Error)
        return (None if fatal else tu)

    def units(self, files):
        # 1. индекс: FUNCTION_DECL(is_definition) / TYPEDEF|STRUCT|ENUM / MACRO
        # 2. на функцию: extent -> реальный C-текст; типы из её поддерева
        #    -> срез объявлений (контекст), а не общий digest
        # 3. упаковка групп под ctx.budget (один вызов ≠ одна функция)
        # 4. file-scope unit: макросы/глобалы/определения типов
        # 5. tu is None -> chunk-движок на этот файл, громко
        ...

    def prompt(self, unit): ...      # тот же каркас, что у chunk
    def render(self, unit, response): return response
    def parse(self, body): ...       # + f["symbol"] из заголовка находки
    def getstat(self): return dict(self.stat)
    def close(self): self.idx = None
