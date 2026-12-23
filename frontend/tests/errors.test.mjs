import assert from "node:assert/strict";
import test from "node:test";

import { getErrorMessage } from "../lib/errors.ts";

test("PDF inspection limits have a specific error instead of an unsafe-content claim", () => {
  assert.equal(
    getErrorMessage("inspection_limit_exceeded"),
    "This PDF is too complex to inspect safely. Try exporting a simpler copy.",
  );
});

test("safety rejections keep the backend reason and a format-neutral fallback", () => {
  assert.equal(
    getErrorMessage("unsafe_document_content", { backendMessage: "  Macro-enabled Office documents are not supported.  " }),
    "Macro-enabled Office documents are not supported.",
  );
  assert.match(getErrorMessage("unsafe_document_content"), /^This file /);
});
