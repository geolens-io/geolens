import { useEffect } from 'react';
import { completeAssetStartup } from '@/lib/stale-asset-reload';

export function AssetStartupReady() {
  useEffect(completeAssetStartup, []);
  return null;
}
