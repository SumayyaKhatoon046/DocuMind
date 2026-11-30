import assert from "node:assert/strict";
import { test } from "node:test";
import { citationLabel } from "../src/utils/citations.js";

test("PDF citations show the real page", () => {
  assert.equal(
    citationLabel({ document_name: "policy.pdf", page: 3, section: null }),
    "policy.pdf, page 3",
  );
});

test("DOCX citations show the paragraph section instead of a guessed page", () => {
  assert.equal(
    citationLabel({ document_name: "handbook.docx", page: null, section: "Paragraph 1" }),
    "handbook.docx, Paragraph 1",
  );
});
