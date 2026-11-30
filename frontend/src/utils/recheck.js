// "Check again" must retry the health probe AND clear a document-list error left over from a
// cold start. Kept in its own module so the recovery rule can be tested with plain Node.
export async function recheck({ check, refresh, hasListError }) {
  await check();
  if (hasListError()) await refresh();
}
