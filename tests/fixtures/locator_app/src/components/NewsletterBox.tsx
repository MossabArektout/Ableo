import "@/styles/newsletter.scss";

export function NewsletterBox() {
  return (
    <section className="newsletter">
      <h2>Stay in the loop</h2>
      <p className="hint">We send one email a month.</p>
      <input type="email" name="email" />
    </section>
  );
}
