from django.core.management.base import BaseCommand

from quiz.models import BankQuestion, Subject
from quiz.services.pdf_extractor import normalize_question_hash

SEED_DATA = [
    {
        "name": "SSC CGL - Quantitative Aptitude",
        "slug": "ssc-cgl-quantitative-aptitude",
        "category": Subject.Category.SSC_GOVT,
        "icon": "📐",
        "description": "Arithmetic, algebra, trigonometry, geometry, and percentage shortcuts for SSC CGL.",
        "questions": [
            ("If a shopkeeper sells an article at Rs. 1,440 after allowing a 20% discount on the marked price, what is the marked price?", {"A": "Rs. 1,720", "B": "Rs. 1,800", "C": "Rs. 1,760", "D": "Rs. 1,840"}, "B", "Selling Price = 80% of MP. So MP = 1440 / 0.8 = Rs. 1,800."),
            ("A train 150 m long crosses a pole in 15 seconds. What is its speed in km/h?", {"A": "32 km/h", "B": "36 km/h", "C": "40 km/h", "D": "45 km/h"}, "B", "Speed = 150/15 = 10 m/s. Converting to km/h: 10 * (18/5) = 36 km/h."),
            ("If x + 1/x = 5, what is the value of x^2 + 1/x^2?", {"A": "21", "B": "23", "C": "25", "D": "27"}, "B", "Using (x + 1/x)^2 = x^2 + 1/x^2 + 2, we get 25 - 2 = 23."),
            ("A can complete a work in 12 days and B in 18 days. Working together, in how many days will they finish the work?", {"A": "6.5 days", "B": "7.2 days", "C": "8 days", "D": "9.6 days"}, "B", "Combined rate = 1/12 + 1/18 = 5/36. Time = 36/5 = 7.2 days."),
            ("The ratio of two numbers is 3:4 and their HCF is 5. What is their LCM?", {"A": "45", "B": "60", "C": "75", "D": "120"}, "B", "Numbers are 15 and 20. LCM(15, 20) = 60."),
            ("If sin(theta) = 3/5 and theta is acute, what is the value of tan(theta)?", {"A": "3/4", "B": "4/3", "C": "4/5", "D": "5/4"}, "A", "By Pythagoras theorem, base = sqrt(5^2 - 3^2) = 4, so tan(theta) = 3/4."),
            ("What is the simple interest on Rs. 8,000 at 7.5% per annum for 4 years?", {"A": "Rs. 2,100", "B": "Rs. 2,400", "C": "Rs. 2,600", "D": "Rs. 2,800"}, "B", "SI = (8000 * 7.5 * 4) / 100 = Rs. 2,400."),
            ("The average of 5 consecutive odd numbers is 27. What is the largest of these numbers?", {"A": "29", "B": "31", "C": "33", "D": "35"}, "B", "The middle (3rd) number is 27, so the numbers are 23, 25, 27, 29, 31."),
            ("If the radius of a circle is increased by 10%, by what percentage does its area increase?", {"A": "10%", "B": "20%", "C": "21%", "D": "25%"}, "C", "Successive percentage change: 10 + 10 + (10*10)/100 = 21%."),
            ("A sum of money doubles itself in 8 years at simple interest. What is the rate of interest per annum?", {"A": "10%", "B": "12.5%", "C": "15%", "D": "16%"}, "B", "Rate = (100 * 1) / 8 = 12.5% per annum."),
            ("If the cost price of 15 pens equals the selling price of 12 pens, what is the profit percentage?", {"A": "20%", "B": "25%", "C": "30%", "D": "33.33%"}, "B", "Profit % = ((15 - 12) / 12) * 100 = 25%."),
            ("What is the sum of the interior angles of a regular hexagon?", {"A": "540 degrees", "B": "720 degrees", "C": "900 degrees", "D": "1080 degrees"}, "B", "Sum = (n - 2) * 180 = (6 - 2) * 180 = 720 degrees."),
            ("A boat goes 24 km downstream in 2 hours and returns upstream in 3 hours. What is the speed of the boat in still water?", {"A": "8 km/h", "B": "10 km/h", "C": "11 km/h", "D": "12 km/h"}, "B", "Downstream = 12 km/h, Upstream = 8 km/h. Still water speed = (12 + 8)/2 = 10 km/h."),
        ],
    },
    {
        "name": "SSC CGL - General Awareness & GS",
        "slug": "ssc-cgl-general-awareness",
        "category": Subject.Category.SSC_GOVT,
        "icon": "🏛️",
        "description": "Indian Polity, History, Geography, General Science, and Static GK for SSC CGL.",
        "questions": [
            ("Which Article of the Indian Constitution abolishes 'Untouchability'?", {"A": "Article 15", "B": "Article 17", "C": "Article 19", "D": "Article 21"}, "B", "Article 17 of Part III (Fundamental Rights) abolishes untouchability and forbids its practice."),
            ("Who was the first Governor-General of independent India?", {"A": "C. Rajagopalachari", "B": "Lord Mountbatten", "C": "Dr. Rajendra Prasad", "D": "Lord Wavell"}, "B", "Lord Mountbatten served as the first Governor-General of independent India (1947-1948)."),
            ("Which gas is primarily responsible for the 'greenhouse effect' on Earth?", {"A": "Nitrogen", "B": "Oxygen", "C": "Carbon Dioxide", "D": "Argon"}, "C", "Carbon dioxide (CO2) is the primary anthropogenic greenhouse gas trapping outgoing infrared radiation."),
            ("The Battle of Plassey was fought in which year?", {"A": "1757", "B": "1764", "C": "1775", "D": "1857"}, "A", "The Battle of Plassey took place on 23 June 1757 between the British East India Company and Siraj-ud-Daulah."),
            ("Which river is known as the 'Sorrow of Bihar'?", {"A": "Gandak", "B": "Kosi", "C": "Son", "D": "Damodar"}, "B", "The Kosi River frequently changes course and causes severe floods in Bihar."),
            ("What is the SI unit of electrical resistance?", {"A": "Volt", "B": "Ampere", "C": "Ohm", "D": "Watt"}, "C", "Electrical resistance is measured in Ohms (symbol: Omega)."),
            ("Which vitamin deficiency causes Scurvy?", {"A": "Vitamin A", "B": "Vitamin B1", "C": "Vitamin C", "D": "Vitamin D"}, "C", "Deficiency of Vitamin C (ascorbic acid) leads to scurvy, causing bleeding gums."),
            ("Under which Amendment was the 'Right to Education' (Article 21A) added to the Indian Constitution?", {"A": "42nd Amendment", "B": "44th Amendment", "C": "73rd Amendment", "D": "86th Amendment"}, "D", "The 86th Constitutional Amendment Act, 2002 inserted Article 21A making education a fundamental right."),
            ("Which planet in our solar system has the highest number of confirmed moons?", {"A": "Jupiter", "B": "Saturn", "C": "Uranus", "D": "Neptune"}, "B", "Saturn leads the solar system with over 140 confirmed natural satellites."),
            ("Who authored the ancient Sanskrit treatise 'Arthashastra'?", {"A": "Kalidasa", "B": "Panini", "C": "Kautilya (Chanakya)", "D": "Banabhatta"}, "C", "Kautilya (Vishnugupta/Chanakya) authored the Arthashastra on statecraft and economics."),
            ("Which cell organelle is known as the 'Powerhouse of the Cell'?", {"A": "Ribosome", "B": "Golgi Apparatus", "C": "Mitochondria", "D": "Lysosome"}, "C", "Mitochondria generate most of the cell's supply of ATP via cellular respiration."),
            ("The Tropic of Cancer passes through how many Indian states?", {"A": "6", "B": "7", "C": "8", "D": "9"}, "C", "It passes through 8 states: Gujarat, Rajasthan, MP, Chhattisgarh, Jharkhand, West Bengal, Tripura, and Mizoram."),
            ("Which Five-Year Plan in India was based on the Mahalanobis Model?", {"A": "First Plan", "B": "Second Plan", "C": "Third Plan", "D": "Fifth Plan"}, "B", "The Second Five-Year Plan (1956-1961) followed the P.C. Mahalanobis model focusing on heavy industry."),
        ],
    },
    {
        "name": "SSC CGL - Reasoning & English",
        "slug": "ssc-cgl-reasoning-english",
        "category": Subject.Category.SSC_GOVT,
        "icon": "🧠",
        "description": "Logical series, coding-decoding, analogies, idioms, and grammar for SSC CGL.",
        "questions": [
            ("Find the next number in the series: 3, 7, 15, 31, 63, ?", {"A": "95", "B": "125", "C": "127", "D": "131"}, "C", "Pattern is (prev * 2) + 1: 63 * 2 + 1 = 127."),
            ("If 'MINT' is coded as 'NJOU', how is 'PREP' coded in that language?", {"A": "QSFQ", "B": "QRFQ", "C": "PSFQ", "D": "QSEP"}, "A", "Each letter shifts +1 alphabetically: P->Q, R->S, E->F, P->Q."),
            ("Choose the correct synonym of 'EPHEMERAL':", {"A": "Eternal", "B": "Transient", "C": "Sturdy", "D": "Ancient"}, "B", "'Ephemeral' means lasting for a very short time, synonymous with 'transient'."),
            ("Select the meaning of the idiom: 'To bite the bullet'", {"A": "To give up easily", "B": "To face a difficult situation with courage", "C": "To speak recklessly", "D": "To start a quarrel"}, "B", "'Bite the bullet' means to endure a painful or difficult situation bravely."),
            ("Pointing to a photograph, Rahul said, 'She is the daughter of my grandfather's only son.' How is the girl related to Rahul?", {"A": "Cousin", "B": "Aunt", "C": "Sister", "D": "Niece"}, "C", "Grandfather's only son is Rahul's father; his daughter is Rahul's sister."),
            ("Identify the grammatically correct sentence:", {"A": "Neither of the boys have arrived.", "B": "Neither of the boys has arrived.", "C": "Neither of the boy has arrived.", "D": "Neither of the boys are arriving."}, "B", "'Neither of + plural noun' takes a singular verb ('has')."),
            ("Find the odd one out: 27, 64, 125, 144", {"A": "27", "B": "64", "C": "125", "D": "144"}, "D", "27 (3^3), 64 (4^3), and 125 (5^3) are perfect cubes, while 144 (12^2) is not."),
            ("Doctor : Stethoscope :: Astronomer : ?", {"A": "Microscope", "B": "Telescope", "C": "Barometer", "D": "Periscope"}, "B", "A doctor uses a stethoscope; an astronomer uses a telescope."),
            ("Choose the correct passive voice of: 'The committee approved the proposal.'", {"A": "The proposal is approved by the committee.", "B": "The proposal was approved by the committee.", "C": "The proposal had been approved by the committee.", "D": "The proposal was being approved by the committee."}, "B", "Simple past active ('approved') converts to 'was approved' in passive voice."),
            ("A man walks 5 km North, turns right and walks 3 km, then turns right and walks 5 km. In which direction is he from his starting point?", {"A": "North", "B": "South", "C": "East", "D": "West"}, "C", "North 5 km and South 5 km cancel out, leaving him 3 km East of the start."),
            ("Choose the correctly spelt word:", {"A": "Accomodate", "B": "Acommodate", "C": "Accommodate", "D": "Acomodate"}, "C", "'Accommodate' has double 'c' and double 'm'."),
            ("If 'A' = 1, 'CAT' = 24, then 'DOG' = ?", {"A": "24", "B": "26", "C": "28", "D": "30"}, "B", "D(4) + O(15) + G(7) = 26."),
        ],
    },
    {
        "name": "Banking - IBPS/SBI Prelims",
        "slug": "banking-ibps-sbi-prelims",
        "category": Subject.Category.BANKING,
        "icon": "🏦",
        "description": "Banking awareness, RBI policy, simplification, and reasoning for IBPS/SBI PO & Clerk.",
        "questions": [
            ("What does 'CRR' stand for in Indian banking?", {"A": "Credit Reserve Ratio", "B": "Cash Reserve Ratio", "C": "Capital Risk Ratio", "D": "Current Repo Rate"}, "B", "Cash Reserve Ratio is the percentage of NDTL banks must keep as cash reserves with the RBI."),
            ("Which body regulates the capital markets in India?", {"A": "RBI", "B": "SEBI", "C": "IRDAI", "D": "NABARD"}, "B", "Securities and Exchange Board of India (SEBI) regulates India's securities and capital markets."),
            ("What is the full form of 'IFSC' used in electronic fund transfers?", {"A": "Indian Financial System Code", "B": "International Fund Settlement Code", "C": "Indian Fiscal Service Code", "D": "Interbank Fund System Code"}, "A", "IFSC is an 11-character alphanumeric code identifying bank branches for NEFT/RTGS/IMPS."),
            ("How many digits are there in an IFSC code?", {"A": "9", "B": "10", "C": "11", "D": "12"}, "C", "An IFSC code has 11 characters: first 4 for bank, 5th is '0', last 6 for branch."),
            ("Simplify: 25% of 480 + 15% of 600 = ?", {"A": "190", "B": "200", "C": "210", "D": "220"}, "C", "25% of 480 = 120; 15% of 600 = 90. Sum = 120 + 90 = 210."),
            ("In banking, 'NPA' stands for:", {"A": "Net Profit Asset", "B": "Non-Performing Asset", "C": "National Payment Account", "D": "New Portfolio Allocation"}, "B", "An asset becomes an NPA when principal or interest remains overdue for more than 90 days."),
            ("Which rate is the interest rate at which the RBI lends short-term funds to commercial banks?", {"A": "Reverse Repo Rate", "B": "Repo Rate", "C": "Base Rate", "D": "SLR"}, "B", "Repo Rate is the rate at which the RBI injects liquidity into commercial banks against securities."),
            ("Find the missing number: 12, 18, 30, 54, 102, ?", {"A": "186", "B": "198", "C": "204", "D": "210"}, "B", "Differences double each step: +6, +12, +24, +48, +96. 102 + 96 = 198."),
            ("A sum invested at 10% p.a. compound interest for 2 years yields Rs. 420 interest. What is the principal?", {"A": "Rs. 1,800", "B": "Rs. 2,000", "C": "Rs. 2,100", "D": "Rs. 2,200"}, "B", "Effective CI for 2 years at 10% is 21%. 21% of P = 420 => P = Rs. 2,000."),
            ("Which organization operates the Unified Payments Interface (UPI)?", {"A": "RBI directly", "B": "NPCI", "C": "SBI", "D": "NITI Aayog"}, "B", "National Payments Corporation of India (NPCI) operates UPI, RuPay, and IMPS."),
            ("If 'All banks are branches' and 'Some branches are ATMs', which conclusion definitely follows?", {"A": "All banks are ATMs", "B": "Some ATMs are banks", "C": "Some branches are banks", "D": "No ATM is a bank"}, "C", "'All banks are branches' directly implies 'Some branches are banks'."),
            ("What is the minimum amount for an RTGS transaction in India?", {"A": "Rs. 10,000", "B": "Rs. 50,000", "C": "Rs. 1,00,000", "D": "Rs. 2,00,000"}, "D", "Real Time Gross Settlement (RTGS) is meant for high-value transfers starting at Rs. 2 lakh."),
        ],
    },
    {
        "name": "DBMS & SQL",
        "slug": "dbms",
        "category": Subject.Category.TECHNICAL,
        "icon": "🗄️",
        "description": "Relational algebra, normalization, ACID transactions, SQL, and indexing.",
        "questions": [
            ("Which normal form eliminates transitive dependencies?", {"A": "1NF", "B": "2NF", "C": "3NF", "D": "4NF"}, "C", "3NF removes transitive dependencies of non-prime attributes on candidate keys."),
            ("Which SQL clause is used to filter grouped rows after aggregation?", {"A": "WHERE", "B": "HAVING", "C": "GROUP BY", "D": "ORDER BY"}, "B", "HAVING filters groups created by GROUP BY, whereas WHERE filters individual rows."),
            ("What does the 'I' in ACID stand for?", {"A": "Integrity", "B": "Isolation", "C": "Indexing", "D": "Inheritance"}, "B", "Isolation ensures concurrent transactions do not interfere with each other."),
            ("Which index structure is most commonly used by PostgreSQL and MySQL for range queries?", {"A": "Hash Index", "B": "B+ Tree", "C": "Bitmap Index", "D": "Trie"}, "B", "B+ Trees store sorted keys in leaf nodes linked sequentially for fast range scans."),
            ("A relation is in BCNF if for every non-trivial functional dependency X -> Y:", {"A": "Y is a prime attribute", "B": "X is a superkey", "C": "X is a foreign key", "D": "Y is a superkey"}, "B", "BCNF requires the determinant X of every non-trivial FD to be a superkey."),
            ("Which anomaly occurs when Transaction T1 reads uncommitted data from T2 that later rolls back?", {"A": "Lost Update", "B": "Dirty Read", "C": "Phantom Read", "D": "Deadlock"}, "B", "Reading uncommitted data from another transaction is a Dirty Read."),
            ("Which isolation level prevents dirty reads, non-repeatable reads, and phantom reads?", {"A": "Read Uncommitted", "B": "Read Committed", "C": "Repeatable Read", "D": "Serializable"}, "D", "Serializable is the strictest SQL isolation level."),
            ("In an ER diagram, a weak entity is represented by:", {"A": "Single rectangle", "B": "Double rectangle", "C": "Dashed oval", "D": "Double diamond"}, "B", "Weak entities are drawn with double rectangles and depend on an identifying owner."),
            ("Which command removes all rows from a table quickly without logging individual row deletions?", {"A": "DELETE", "B": "DROP", "C": "TRUNCATE", "D": "REMOVE"}, "C", "TRUNCATE deallocates table data pages in a single operation."),
            ("What is a foreign key?", {"A": "A key that uniquely identifies a row in its own table", "B": "An attribute referencing the primary key of another table", "C": "An encrypted index column", "D": "A composite key with nulls"}, "B", "A foreign key enforces referential integrity between two tables."),
            ("Which join returns all rows from the left table and matching rows from the right table?", {"A": "INNER JOIN", "B": "LEFT OUTER JOIN", "C": "RIGHT OUTER JOIN", "D": "CROSS JOIN"}, "B", "LEFT OUTER JOIN preserves unmatched rows from the left table with NULLs on the right."),
            ("Which schedule property guarantees serializability?", {"A": "Precedence graph has a cycle", "B": "Precedence graph is acyclic", "C": "All locks are shared", "D": "No checkpoints exist"}, "B", "A schedule is conflict-serializable if and only if its precedence graph is acyclic."),
            ("Which relational algebra operation selects specific columns?", {"A": "Selection (sigma)", "B": "Projection (pi)", "C": "Cartesian Product", "D": "Division"}, "B", "Projection (pi) picks vertical attributes (columns), while Selection picks horizontal rows."),
            ("Two-Phase Locking (2PL) guarantees:", {"A": "Deadlock freedom", "B": "Conflict serializability", "C": "Zero lock overhead", "D": "Starvation freedom"}, "B", "2PL ensures conflict serializability, though deadlocks can still occur."),
            ("What is a clustered index?", {"A": "An index stored in a separate file from table data", "B": "An index that determines the physical storage order of table rows", "C": "An index on boolean columns only", "D": "A hash-based secondary index"}, "B", "A table can have at most one clustered index because it dictates physical row order."),
        ],
    },
    {
        "name": "Operating Systems",
        "slug": "operating-systems",
        "category": Subject.Category.TECHNICAL,
        "icon": "⚙️",
        "description": "CPU scheduling, deadlocks, virtual memory, and synchronization.",
        "questions": [
            ("Which CPU scheduling algorithm can cause starvation for long processes?", {"A": "FCFS", "B": "Round Robin", "C": "Shortest Job First (SJF)", "D": "FIFO"}, "C", "In SJF/SRTF, continuous short jobs can starve longer jobs indefinitely."),
            ("Which of the following is NOT one of Coffman's four deadlock conditions?", {"A": "Mutual Exclusion", "B": "Hold and Wait", "C": "Preemption", "D": "Circular Wait"}, "C", "The four conditions are Mutual Exclusion, Hold and Wait, No Preemption, and Circular Wait."),
            ("What does the TLB (Translation Lookaside Buffer) cache?", {"A": "Disk blocks", "B": "Recent virtual-to-physical page translations", "C": "CPU registers", "D": "Network packets"}, "B", "The TLB is a hardware cache for page table entries to speed up address translation."),
            ("Thrashing occurs when:", {"A": "CPU utilization is 100% on user code", "B": "The system spends more time paging than executing", "C": "A process enters a zombie state", "D": "Interrupts are disabled"}, "B", "Insufficient frames cause excessive page faults and plummeting CPU utilization."),
            ("Which system call creates a new child process in Unix/Linux?", {"A": "exec()", "B": "fork()", "C": "wait()", "D": "kill()"}, "B", "fork() duplicates the calling process to create a child process."),
            ("A binary semaphore initialized to 1 is functionally equivalent to:", {"A": "Counting barrier", "B": "Mutex lock", "C": "Condition variable", "D": "Spin counter"}, "B", "A binary semaphore with value 1 enforces mutual exclusion between threads."),
            ("Which page replacement algorithm suffers from Belady's Anomaly?", {"A": "LRU", "B": "Optimal", "C": "FIFO", "D": "LFU"}, "C", "In FIFO, adding more physical frames can paradoxically increase page faults."),
            ("What is a zombie process?", {"A": "A process waiting for disk I/O", "B": "A terminated process whose exit status has not been read by its parent", "C": "A background daemon", "D": "A process in deadlock"}, "B", "It remains in the process table until the parent calls wait()."),
            ("Banker's Algorithm is used for:", {"A": "Deadlock detection", "B": "Deadlock avoidance", "C": "Disk scheduling", "D": "Page replacement"}, "B", "Banker's Algorithm checks for a safe sequence before granting resource requests."),
            ("Which disk scheduling algorithm moves the head from one end to the other like an elevator?", {"A": "FCFS", "B": "SSTF", "C": "SCAN", "D": "Random"}, "C", "SCAN (elevator algorithm) services requests in one direction until the end, then reverses."),
            ("Context switching overhead primarily involves saving and restoring:", {"A": "Hard disk partitions", "B": "CPU registers and Process Control Block (PCB)", "C": "DNS cache", "D": "Swap space"}, "B", "The OS saves the outgoing process's PCB/registers and loads the incoming one's."),
            ("Which memory allocation strategy searches for the smallest hole that is big enough?", {"A": "First Fit", "B": "Best Fit", "C": "Worst Fit", "D": "Next Fit"}, "B", "Best Fit picks the smallest free partition that accommodates the process."),
            ("Threads within the same process share:", {"A": "Stack and registers", "B": "Code, data, and heap segments", "C": "Program counter", "D": "Thread ID"}, "B", "Threads share address space (code, data, heap, open files) but have private stacks/registers."),
            ("What is an interrupt vector?", {"A": "A list of running processes", "B": "An array of pointers to interrupt service routines (ISRs)", "C": "A virtual memory table", "D": "A CPU clock multiplier"}, "B", "The CPU uses the interrupt vector to jump to the matching ISR handler."),
            ("In virtual memory, internal fragmentation occurs in:", {"A": "Paging", "B": "Pure segmentation", "C": "Linked allocation", "D": "Contiguous swapping"}, "A", "The last page of a process may not be completely filled, causing internal fragmentation."),
        ],
    },
    {
        "name": "Python & Data Structures",
        "slug": "python-data-structures",
        "category": Subject.Category.TECHNICAL,
        "icon": "🐍",
        "description": "Python internals, GIL, generators, trees, graphs, and algorithm complexity.",
        "questions": [
            ("What is the average time complexity of looking up a key in a Python dict?", {"A": "O(n)", "B": "O(log n)", "C": "O(1)", "D": "O(n log n)"}, "C", "Python dicts are implemented as hash tables with O(1) average lookup."),
            ("Which keyword turns a Python function into a lazy generator?", {"A": "return", "B": "yield", "C": "async", "D": "lambda"}, "B", "Using yield pauses execution and produces values lazily one at a time."),
            ("Which Python data type is immutable?", {"A": "list", "B": "dict", "C": "set", "D": "tuple"}, "D", "Tuples cannot be modified after creation, unlike lists, dicts, and sets."),
            ("What does the Global Interpreter Lock (GIL) in CPython prevent?", {"A": "All network I/O", "B": "Multiple threads from executing Python bytecode simultaneously", "C": "Multiprocessing", "D": "Asyncio coroutines"}, "B", "Only one thread executes Python bytecode at a time per CPython process."),
            ("Which magic method is called when you use `len(obj)`?", {"A": "__size__", "B": "__count__", "C": "__len__", "D": "__length__"}, "C", "len(obj) invokes obj.__len__()."),
            ("Which traversal of a Binary Search Tree (BST) yields elements in sorted ascending order?", {"A": "Preorder", "B": "Inorder", "C": "Postorder", "D": "Level-order"}, "B", "Inorder traversal (Left -> Root -> Right) visits BST nodes in sorted order."),
            ("Which algorithm finds the shortest path in an unweighted graph?", {"A": "DFS", "B": "BFS", "C": "Kruskal's", "D": "Prim's"}, "B", "Breadth-First Search explores nodes layer by layer, guaranteeing shortest hop count."),
            ("What is the worst-case time complexity of QuickSort?", {"A": "O(n)", "B": "O(n log n)", "C": "O(n^2)", "D": "O(log n)"}, "C", "Poor pivot choices (e.g., already sorted input with first/last pivot) yield O(n^2)."),
            ("Which data structure is used to implement a Priority Queue efficiently?", {"A": "Stack", "B": "Binary Heap", "C": "Linked List", "D": "Hash Set"}, "B", "A Binary Heap supports O(log n) insert and extract-min/max, with O(1) peek."),
            ("Dijkstra's algorithm fails when a graph contains:", {"A": "Cycles", "B": "Negative edge weights", "C": "Disconnected components", "D": "Directed edges"}, "B", "Dijkstra assumes path costs never decrease when adding edges; negative weights break this."),
            ("Which data structure from `collections` gives O(1) appends and pops from both ends?", {"A": "list", "B": "deque", "C": "Counter", "D": "OrderedDict"}, "B", "collections.deque is a doubly-ended queue with O(1) popleft() and append()."),
            ("Topological sorting is possible ONLY on:", {"A": "Undirected trees", "B": "Directed Acyclic Graphs (DAGs)", "C": "Complete graphs", "D": "Bipartite graphs"}, "B", "A cycle prevents any linear ordering where all edges point forward."),
            ("Which data structure is ideal for prefix/autocomplete string searches?", {"A": "Stack", "B": "Trie (Prefix Tree)", "C": "Circular Queue", "D": "Adjacency Matrix"}, "B", "A Trie indexes strings character-by-character for O(L) prefix lookups."),
            ("A Fisher-Yates shuffle runs in what time complexity for n elements?", {"A": "O(n)", "B": "O(n log n)", "C": "O(n^2)", "D": "O(1)"}, "A", "Each element is swapped once in a single linear pass, taking O(n) time."),
            ("What happens when you mutate a default list argument `def f(x=[]):`?", {"A": "A fresh list is created on every call", "B": "The same list object is shared across calls", "C": "Python raises a SyntaxError", "D": "The list becomes a tuple"}, "B", "Default arguments are evaluated once at function definition time."),
        ],
    },
]


class Command(BaseCommand):
    help = "Seed predefined Govt (SSC CGL, Banking) and Technical subjects with unique exam MCQs."

    def handle(self, *args, **options):
        total_created = 0
        for subject_data in SEED_DATA:
            subject, _ = Subject.objects.update_or_create(
                slug=subject_data["slug"],
                defaults={
                    "name": subject_data["name"],
                    "category": subject_data["category"],
                    "icon": subject_data["icon"],
                    "description": subject_data["description"],
                },
            )
            bank_objects = [
                BankQuestion(
                    subject=subject,
                    question_hash=normalize_question_hash(q_text),
                    question_text=q_text,
                    options=options_dict,
                    correct_option=correct,
                    explanation=explanation,
                )
                for q_text, options_dict, correct, explanation in subject_data["questions"]
            ]
            created = BankQuestion.objects.bulk_create(bank_objects, ignore_conflicts=True)
            total_created += len(created)

        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded {len(SEED_DATA)} subjects ({total_created} new questions added; "
                f"{BankQuestion.objects.count()} total in bank)."
            )
        )
