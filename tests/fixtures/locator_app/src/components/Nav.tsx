import Image from "next/image";
import Link from "next/link";
import logo from "@/../public/logo.png";
import styles from "./Nav.module.css";
import { cn } from "@/lib/cn";

export function Nav({ active }: { active?: string }) {
  return (
    <header className="flex items-center justify-between p-4">
      <Link href="/" className="flex items-center gap-2">
        <Image src={logo} width={32} height={32} className={styles.logo} />
        <span className="font-semibold">Acme</span>
      </Link>
      <nav className="flex gap-4">
        <Link href="/pricing" className={cn("nav-link", active === "pricing" && "font-bold")}>
          Pricing
        </Link>
        <Link href="/blog/hello" className={cn("nav-link", active === "blog" && "font-bold")}>
          Blog
        </Link>
      </nav>
    </header>
  );
}
