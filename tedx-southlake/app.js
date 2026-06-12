function toggleMenu() {
  const menu = document.getElementById('mobileMenu');
  menu.classList.toggle('open');
}

function submitForm(e) {
  e.preventDefault();
  const form = document.getElementById('applyForm');
  const success = document.getElementById('formSuccess');
  form.style.display = 'none';
  success.classList.add('visible');
  window.scrollTo({ top: success.offsetTop - 100, behavior: 'smooth' });
}

// Navbar scroll effect
window.addEventListener('scroll', () => {
  const nav = document.querySelector('.navbar');
  if (window.scrollY > 60) {
    nav.style.background = 'rgba(0,0,0,0.97)';
  } else {
    nav.style.background = 'rgba(0,0,0,0.92)';
  }
});

// Animate sections on scroll
const observer = new IntersectionObserver((entries) => {
  entries.forEach(entry => {
    if (entry.isIntersecting) {
      entry.target.style.opacity = '1';
      entry.target.style.transform = 'translateY(0)';
    }
  });
}, { threshold: 0.1 });

document.querySelectorAll('.about-card, .event-detail-item, .theme-text').forEach(el => {
  el.style.opacity = '0';
  el.style.transform = 'translateY(20px)';
  el.style.transition = 'opacity 0.5s ease, transform 0.5s ease';
  observer.observe(el);
});
