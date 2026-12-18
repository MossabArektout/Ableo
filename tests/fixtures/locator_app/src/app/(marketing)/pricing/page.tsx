import { PlanCard } from "@/components/PlanCard";
import { Modal } from "@/components/Modal";

export const metadata = { title: "Pricing" };

const plans = [
  { name: "Starter", price: "€9" },
  { name: "Pro", price: "€29" },
];

export default function PricingPage() {
  return (
    <main className="mx-auto max-w-5xl p-6">
      <h1 className="text-3xl font-bold">Pricing</h1>
      <div className="grid gap-4 md:grid-cols-2">
        {plans.map((p) => (
          <PlanCard key={p.name} {...p} />
        ))}
      </div>
      <button className="icon-btn" type="button">
        <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M3 12h18" /></svg>
      </button>
      <Modal />
    </main>
  );
}
