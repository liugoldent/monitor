import { loadMongoStrategies } from '../server/mongo-data.mjs';
import { allowGet, requestsImmediateStrategies, setStrategyCacheControl } from '../server/api-request.mjs';
import { cachedHStrategyData } from '../server/strategy-cache.mjs';

export default async function handler(req, res) {
  if (!allowGet(req, res)) return;
  try {
    const url = new URL(req.url, 'https://localhost');
    const immediately = requestsImmediateStrategies(url);
    const result = await cachedHStrategyData('strategies', immediately, () => loadMongoStrategies(immediately));
    setStrategyCacheControl(res, immediately);
    res.status(200).json(result);
  } catch (error) {
    console.error(error);
    res.setHeader('Cache-Control', 'no-store');
    res.status(500).json({ error: '無法讀取 MongoDB 策略資料' });
  }
}
