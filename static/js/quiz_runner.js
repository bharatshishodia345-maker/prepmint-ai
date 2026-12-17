(function () {
    const dataEl = document.getElementById("quiz-questions-data");
    if (!dataEl) return;

    const questions = JSON.parse(dataEl.textContent);
    const total = questions.length;
    if (total === 0) return;

    const stage = document.getElementById("quiz-stage");
    const progressEl = document.getElementById("quiz-progress");
    const prevBtn = document.getElementById("prev-btn");
    const nextBtn = document.getElementById("next-btn");
    const answersInput = document.getElementById("answers-json-input");
    const form = document.getElementById("quiz-form");

    let currentIndex = 0;
    const answers = Object.create(null); // O(1) lookup/update by question.id

    function renderQuestion(index) {
        const q = questions[index]; // O(1) array indexing
        progressEl.textContent = `Question ${index + 1} of ${total}`;
        prevBtn.disabled = index === 0;
        nextBtn.disabled = index === total - 1;

        stage.innerHTML = "";
        const title = document.createElement("p");
        const strong = document.createElement("strong");
        strong.textContent = `${index + 1}. ${q.question_text}`;
        title.appendChild(strong);
        stage.appendChild(title);

        const qKey = String(q.id);
        ["A", "B", "C", "D"].forEach((optKey) => {
            if (!q.options || !q.options[optKey]) return;
            const label = document.createElement("label");
            label.className = "option-label";

            const radio = document.createElement("input");
            radio.type = "radio";
            radio.name = `active_question_${qKey}`;
            radio.value = optKey;
            radio.checked = answers[qKey] === optKey;
            radio.addEventListener("change", () => {
                answers[qKey] = optKey;
                answersInput.value = JSON.stringify(answers);
            });

            const span = document.createElement("span");
            span.textContent = ` ${optKey}. ${q.options[optKey]}`;

            label.appendChild(radio);
            label.appendChild(span);
            stage.appendChild(label);
        });
    }

    prevBtn.addEventListener("click", () => {
        if (currentIndex > 0) {
            currentIndex -= 1;
            renderQuestion(currentIndex);
        }
    });

    nextBtn.addEventListener("click", () => {
        if (currentIndex < total - 1) {
            currentIndex += 1;
            renderQuestion(currentIndex);
        }
    });

    form.addEventListener("submit", () => {
        answersInput.value = JSON.stringify(answers);
    });

    renderQuestion(0);
})();
