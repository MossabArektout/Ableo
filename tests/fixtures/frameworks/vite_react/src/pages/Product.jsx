import { useParams } from "react-router-dom";

export default function Product() {
  const { id } = useParams();
  return (
    <main>
      <h1>Product {id}</h1>
      <input type="text" name="qty" />
    </main>
  );
}
