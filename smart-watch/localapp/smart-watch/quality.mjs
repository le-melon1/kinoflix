export const QUALITY_PREFER = 'prefer-1080';
export const QUALITY_ONLY = 'only-1080';

// Letterbox bars can be absent from the encoded frame (e.g. 1920×804).
export function qualityTier(width = 0, height = 0) {
  if (width >= 3760 || height >= 2120) return 2160;
  if (width >= 2520 || height >= 1410) return 1440;
  if (width >= 1880 || height >= 1060) return 1080;
  if (width >= 1250 || height >= 700) return 720;
  if (width >= 840 || height >= 468) return 480;
  return height;
}

export function compareQuality(a, b) {
  const aTier = qualityTier(a.width, a.height);
  const bTier = qualityTier(b.width, b.height);
  const priority = tier => tier === 1080 ? 3000 : tier > 1080 ? 2000 - tier / 10 : tier;
  return priority(bTier) - priority(aTier) ||
    (b.width || 0) * (b.height || 0) - (a.width || 0) * (a.height || 0);
}

export function chooseQuality(variants, mode) {
  const sorted = variants.filter(v => v.width > 0 || v.height > 0).sort(compareQuality);
  return mode === QUALITY_ONLY ? sorted.find(v => qualityTier(v.width, v.height) === 1080) : sorted[0];
}

export function readQualityMode() {
  try {
    return localStorage.getItem('smart-watch-quality') === QUALITY_ONLY ? QUALITY_ONLY : QUALITY_PREFER;
  } catch {
    return QUALITY_PREFER;
  }
}
