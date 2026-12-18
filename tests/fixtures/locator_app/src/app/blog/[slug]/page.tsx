import { NewsletterBox } from "@/components/NewsletterBox";

export async function generateMetadata() {
  return {};
}

export default function BlogPost() {
  return (
    <article className="prose mx-auto p-6">
      <h1>Hello world</h1>
      <button className="icon-btn" type="button">
        <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M3 12h18" /></svg>
      </button>
      <NewsletterBox />
    </article>
  );
}
