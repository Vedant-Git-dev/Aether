import { useEffect, useRef, useState } from "react";
import { Button, Card } from "./ui.jsx";

export function useListDetail() {
  const [selected, setSelected] = useState(null);
  const list = useRef(null);
  const returnTo = useRef(null);

  useEffect(() => {
    if (selected !== null || returnTo.current === null) return;
    const id = CSS.escape(String(returnTo.current));
    list.current?.querySelector(`[data-detail-id="${id}"]`)?.focus();
    returnTo.current = null;
  }, [selected]);

  return {
    list,
    selected,
    open: setSelected,
    close: () => {
      returnTo.current = selected;
      setSelected(null);
    },
  };
}

export default function ListDetail({ title, backLabel, onBack, children }) {
  const heading = useRef(null);
  useEffect(() => heading.current?.focus(), []);

  return (
    <section aria-labelledby="list-detail-title">
      <Card className="p-4">
        <h2 id="list-detail-title" ref={heading} tabIndex={-1} className="break-words font-semibold text-ink">
          {title}
        </h2>
        {children}
      </Card>
      <Button onClick={onBack} className="mt-3">{backLabel}</Button>
    </section>
  );
}
