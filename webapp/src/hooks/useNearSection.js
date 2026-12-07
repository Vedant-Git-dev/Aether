import { useEffect, useState } from "react";

export function useNearSection(ref, enabled = true, requested = false) {
  const [near, setNear] = useState(false);
  useEffect(() => {
    if (!enabled || near || requested || !ref.current) return;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) setNear(true);
    });
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, [enabled, near, ref, requested]);
  return enabled && (near || requested);
}
