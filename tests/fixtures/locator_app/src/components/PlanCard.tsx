type Props = { name: string; price: string };

export function PlanCard({ name, price }: Props) {
  return (
    <div className="rounded-xl border p-6 shadow">
      <h3 className="text-lg font-semibold">{name}</h3>
      <p className="text-sm text-gray-400">{price} / month</p>
      <a href="/signup" className="mt-4 inline-block">
        <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M5 12h14" /></svg>
      </a>
    </div>
  );
}
