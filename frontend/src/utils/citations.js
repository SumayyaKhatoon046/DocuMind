// Human-readable citation label. PDFs have real pages; DOCX files have a paragraph-based
// section instead. A page is never invented for a DOCX source.
export function citationLabel(source) {
  const parts = [source?.document_name];
  if (source?.page != null) parts.push(`page ${source.page}`);
  else if (source?.section) parts.push(source.section);
  return parts.filter(Boolean).join(", ");
}
