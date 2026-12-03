export default function Section({ id, children, className = "", containerClassName = "" }) {
  return (
    <section id={id} className={`scroll-mt-20 px-4 py-16 sm:px-6 md:py-24 ${className}`}>
      <div className={`mx-auto max-w-7xl ${containerClassName}`}>{children}</div>
    </section>
  );
}
