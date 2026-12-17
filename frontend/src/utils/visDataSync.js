/**
 * Incrementally synchronize a vis-data DataSet with a target array of items
 * (removing stale IDs and upserting additions/style changes without destroying the graph).
 */
export function syncVisDataSet(dataSet, nextItems) {
  if (!dataSet) return;
  const items = Array.isArray(nextItems) ? nextItems : [];
  const nextIds = new Set(items.map((item) => item.id));
  const staleIds = dataSet.getIds().filter((id) => !nextIds.has(id));
  if (staleIds.length > 0) {
    dataSet.remove(staleIds);
  }
  if (items.length > 0) {
    dataSet.update(items);
  }
}
